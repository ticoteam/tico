"""The HTTP contract. Unknown fields fail validation rather than changing identity."""

from typing import Annotated, Any, Literal

import json
import re

from pydantic import (
    AfterValidator,
    BeforeValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    WrapValidator,
    model_serializer,
    model_validator,
)

from .models_base import (
    Text as Text,
    ID as ID,
    Slug as Slug,
    repo_reference as repo_reference,
    Repo as Repo,
    Contract as Contract,
    VisualRef as VisualRef,
    Attachment as Attachment,
    Delivery as Delivery,
    DeferFor as DeferFor,
)
from .models_tasks import (
    Lane as Lane,
    TaskNumber as TaskNumber,
    RelationKind as RelationKind,
    TaskRelationRef as TaskRelationRef,
    ReaderName as ReaderName,
    one_reader_list as one_reader_list,
    Version as Version,
    Why as Why,
    CompactAt as CompactAt,
    OutputStyle as OutputStyle,
    Verbosity as Verbosity,
    TaskCreate as TaskCreate,
    TaskFile as TaskFile,
    Availability as Availability,
    TaskRunModel as TaskRunModel,
    NoteCreate as NoteCreate,
    TaskUpdate as TaskUpdate,
    TaskDone as TaskDone,
    TaskMove as TaskMove,
    TaskMovePlace as TaskMovePlace,
    TaskManyOf as TaskManyOf,
    TaskMoveMany as TaskMoveMany,
    TaskOwnerMany as TaskOwnerMany,
    TaskSnoozeMany as TaskSnoozeMany,
    TaskQueue as TaskQueue,
    TaskRelease as TaskRelease,
    TaskOwner as TaskOwner,
    TaskSnooze as TaskSnooze,
    TaskWhy as TaskWhy,
    TaskAsk as TaskAsk,
    TaskOkGive as TaskOkGive,
    TaskOkAsk as TaskOkAsk,
    OkUse as OkUse,
    TaskAskAnswer as TaskAskAnswer,
    TaskPageAttach as TaskPageAttach,
    TaskAskGive as TaskAskGive,
    TaskFilter as TaskFilter,
    TaskBulk as TaskBulk,
    PipelineRecord as PipelineRecord,
    PipelineRetire as PipelineRetire,
    PipelineFromPreset as PipelineFromPreset,
    ReleaseScheduleUpdate as ReleaseScheduleUpdate,
    ReleaseNow as ReleaseNow,
    FactoryNew as FactoryNew,
    FileReview as FileReview,
    FileVersionEdit as FileVersionEdit,
    TaskComment as TaskComment,
    Question as Question,
    ChatQuestion as ChatQuestion,
    QuestionGive as QuestionGive,
    TaskReaders as TaskReaders,
    TaskReaderList as TaskReaderList,
    TaskFollower as TaskFollower,
    TaskLink as TaskLink,
    TaskRelation as TaskRelation,
    TaskMerge as TaskMerge,
    TaskParent as TaskParent,
)
from .models_goals import (
    GoalCreate as GoalCreate,
    GoalStatus as GoalStatus,
    GoalReopen as GoalReopen,
    GoalUpdate as GoalUpdate,
    GoalRefresh as GoalRefresh,
    GoalCheckin as GoalCheckin,
    KpiTarget as KpiTarget,
    KpiCreate as KpiCreate,
    KpiUpdate as KpiUpdate,
    GoalKpiLink as GoalKpiLink,
    KpiReading as KpiReading,
    GoalProposalCreate as GoalProposalCreate,
    GoalProposal as GoalProposal,
    GoalProposalDecision as GoalProposalDecision,
    GoalProposalReason as GoalProposalReason,
    GoalReadBack as GoalReadBack,
    GoalWhy as GoalWhy,
    MarketReport as MarketReport,
    MarketAsk as MarketAsk,
    StrategyDraft as StrategyDraft,
    StrategyVision as StrategyVision,
    StrategyPublish as StrategyPublish,
    StrategyDraftFrom as StrategyDraftFrom,
    LensRun as LensRun,
    LensApply as LensApply,
    StrategyBetCreate as StrategyBetCreate,
    StrategyBetUpdate as StrategyBetUpdate,
    MarketEvidenceCreate as MarketEvidenceCreate,
    MarketEntityCreate as MarketEntityCreate,
    MarketEntityWrite as MarketEntityWrite,
    MarketEdgeCreate as MarketEdgeCreate,
    MarketResolve as MarketResolve,
    MarketApply as MarketApply,
    MarketImport as MarketImport,
    MarketUnverified as MarketUnverified,
    MarketSweep as MarketSweep,
    MarketRefresh as MarketRefresh,
    MarketPage as MarketPage,
)
from .models_team import (
    BotOwners as BotOwners,
    AccessAudience as AccessAudience,
    BotAccess as BotAccess,
    TeammateAccess as TeammateAccess,
    INSTRUCTIONS_MAX as INSTRUCTIONS_MAX,
    BotRegister as BotRegister,
    CopiedTool as CopiedTool,
    BotCopy as BotCopy,
    BotUpdateFromOriginal as BotUpdateFromOriginal,
    SuggestedFile as SuggestedFile,
    BotSuggest as BotSuggest,
    SkillCopy as SkillCopy,
    SkillFile as SkillFile,
    SkillSource as SkillSource,
    SkillPropose as SkillPropose,
    SkillApprove as SkillApprove,
    SkillDecline as SkillDecline,
    SkillInstall as SkillInstall,
    SkillTarget as SkillTarget,
    SkillInstallBulk as SkillInstallBulk,
    BotCoOwners as BotCoOwners,
    GroupMembers as GroupMembers,
    GroupCreate as GroupCreate,
    GroupUpdate as GroupUpdate,
    ReportOrder as ReportOrder,
    BotDefinitionCreate as BotDefinitionCreate,
    BotBranch as BotBranch,
    OnboardingComplete as OnboardingComplete,
    SeatCreate as SeatCreate,
    SeatBatchCreate as SeatBatchCreate,
    SeatUpdate as SeatUpdate,
    SeatDraft as SeatDraft,
    SeatHire as SeatHire,
    BotArchive as BotArchive,
    BotDefinitionUpdate as BotDefinitionUpdate,
    BotGoals as BotGoals,
    RoutineKey as RoutineKey,
    RoutineCreate as RoutineCreate,
    RoutineUpdate as RoutineUpdate,
    PersonUpdate as PersonUpdate,
    BotPlacement as BotPlacement,
    BotModel as BotModel,
    BotFallbackChoice as BotFallbackChoice,
    BotFallback as BotFallback,
    BotTurnsAtOnce as BotTurnsAtOnce,
    BotManagesReports as BotManagesReports,
    BotTaskChoice as BotTaskChoice,
    BotTaskModel as BotTaskModel,
    BotCompactAt as BotCompactAt,
    BotOutputStyle as BotOutputStyle,
    BotVerbosity as BotVerbosity,
    BotTaskCondition as BotTaskCondition,
    BotTaskTab as BotTaskTab,
    SIDEBAR_ITEMS as SIDEBAR_ITEMS,
    SIDEBAR_WIDGETS as SIDEBAR_WIDGETS,
    BotSidebarWidget as BotSidebarWidget,
    BotSidebarWidgetEdit as BotSidebarWidgetEdit,
    BotTaskTabs as BotTaskTabs,
    BotTransitionCreate as BotTransitionCreate,
    AccessPersonAdd as AccessPersonAdd,
    AccessPersonEdit as AccessPersonEdit,
    AccessLimits as AccessLimits,
    PageOwnerSet as PageOwnerSet,
    KeyGrantRow as KeyGrantRow,
    KeyGrantProposal as KeyGrantProposal,
    PageChatCardRow as PageChatCardRow,
    PageChatCard as PageChatCard,
    KeyGrantGrant as KeyGrantGrant,
    AccessRules as AccessRules,
    AccessAllowUpdate as AccessAllowUpdate,
    OwnerTransfer as OwnerTransfer,
    OwnerEmailChange as OwnerEmailChange,
)


def _weekly_runtime(value):
    from clients.harness_manifests import caps

    if not caps(value).get("weekly_usage"):
        raise ValueError("this runtime reports no weekly usage")
    return value


# A runtime whose subscription has a weekly allowance (its manifest's `weekly_usage`).
WeeklyRuntime = Annotated[str, Field(max_length=40), AfterValidator(_weekly_runtime)]
# A person chooses how work reaches the company from a fixed list. Both spellings are
# accepted so the wizard may send either the answer or the catalog tag it maps to.
WorkArrival = Literal["email", "slack", "crm", "tickets", "uses_email", "uses_slack", "uses_crm", "uses_tickets"]


class TurnLevels(Contract):
    warning_per_person: Annotated[int, Field(strict=True, ge=1, le=10000)] = 40
    stop_per_person: Annotated[int, Field(strict=True, ge=1, le=10000)] = 100

    @model_validator(mode='after')
    def ordered(self):
        if self.warning_per_person > self.stop_per_person:
            raise ValueError('The warning level must not exceed the stop level')
        return self


class ConversationCreate(Contract):
    participants: list[ID] = Field(min_length=1, max_length=20)
    kind: Literal["chat", "notice"] = "chat"
    subject: str = Field(default="", max_length=300)


class MessageCreate(Contract):
    command: bool = False
    to: ID
    text: Text
    conversation_id: ID | None = None
    kind: Literal["say", "notice", "steer"] = "say"
    refs: dict = Field(default_factory=dict)
    in_reply_to: ID | None = None
    wait_s: int | None = Field(default=None, ge=0, le=300)
    # Versions of files in this conversation, shown with the message (backend/visuals.py), in this order.
    attachments: list[Attachment] = Field(default_factory=list, max_length=10)
    # A bot's message to a bot waits for that bot's next run unless it needs action now (backend/bot_to_bot.py).
    needs_action: bool = False
    # Omitted: a person's message to a bot is queued; a bot's follows bot_to_bot as before.
    delivery: Delivery | None = None
    defer_for: DeferFor | None = None


class ChatCreate(Contract):
    command: bool = False
    text: Text
    delivery: Delivery | None = None
    defer_for: DeferFor | None = None
    refs: dict = Field(default_factory=dict)
    attachments: list[Attachment] = Field(default_factory=list, max_length=10)
    # With files uploaded alongside (POST /api/v2/uploads/chat/{bot}): each one's caption, in upload order.
    titles: list[Annotated[StrictStr, Field(max_length=200)]] = Field(default_factory=list, max_length=10)


class BatchStart(Contract):
    """Which part of the list: omitted for all of it, `next` for the bot that most needs the
    person, a bot slug or person for theirs, `me` for the person's own (backend/batch.py)."""

    bot: str | None = Field(default=None, max_length=80)


class BatchRespond(Contract):
    kind: Literal["decide", "needs_info", "instruct", "rule", "skip", "later"]
    text: str = Field(default="", max_length=4000)
    item: int | None = Field(default=None, ge=1)  # 1-based position; the current item when omitted
    decision: Literal["ok", "send_back", "done", "close"] | None = None
    heard: str = Field(default="", max_length=2000)  # what the person actually said, when spoken
    until: str | None = Field(default=None, max_length=40)


class ChangelogPost(Contract):
    title: str = Field(min_length=1, max_length=90)
    bullets: list[str] = Field(min_length=1, max_length=12)


class ChangelogRead(Contract):
    ids: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(max_length=250)


class Preference(Contract):
    value: dict | list | str | int | float | bool | None = None


# Getting started (backend/getting_started.py). The state is the person's own choices only;
# the checklist's ticks are computed, never sent.
class GettingStartedState(Contract):
    tour: bool | None = None
    checklist: bool | None = None
    skip: str | None = Field(default=None, max_length=32)


class GettingStartedMarket(Contract):
    text: str = Field(min_length=1, max_length=8000)


# The company at the top of Goals (backend/company.py): only the fields sent change.
class CompanyUpdate(Contract):
    vision: str | None = Field(default=None, max_length=4000)
    description: str | None = Field(default=None, max_length=10_000)


# What a person's chat bot learned (backend/learned.py): one short line, in their own layer or the company's.
class LearnedAdd(Contract):
    layer: Literal["personal", "company"] = "personal"
    text: str = Field(min_length=1, max_length=2000)


class LearnedEdit(Contract):
    text: str = Field(min_length=1, max_length=2000)


class AssistantViewerAdd(Contract):
    bot: str = Field(min_length=1, max_length=200)  # its slug or id


class AssistantViewerLearned(Contract):
    include_learned: bool


class AssistantOkSettings(Contract):
    """Whether your Assistant gives OKs for you when you tell it to (backend/assistant_oks.py)."""

    gives_oks: bool


class StatusUpdate(Contract):
    state: str | None = None
    focus: str = Field(default="", max_length=2000)
    task_id: ID | None = None


class QuarantineClear(Contract):
    note: str = Field(default="", max_length=2000)  # optional
    # Agent Ops lifting it because a person asked in chat: checked as that person (backend/app.py).
    on_behalf_of: ID | None = None


class EnrollmentRequest(Contract):
    operator: ID | None = None


class Enrollment(Contract):
    code: str = Field(min_length=32, max_length=200)
    label: str = Field(min_length=1, max_length=100)
    platform: str = Field(default="", max_length=100)
    device_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class SlashCommand(Contract):
    # A bot's own Claude Code skills and commands may use "_" and ":" (runner-rs/src/goals.rs, repo_commands).
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_:-]{0,63}$")
    args: str = Field(default="", max_length=100)
    help: str = Field(default="", max_length=300)
    kind: Literal["tico", "harness"] = "harness"
    sub: list[str] | None = None


# Text that reads like a credential: a known key prefix, a JWT, or one unbroken run of 32 or more key characters
# (runner-rs/src/accounts.rs token_like).
TOKEN_LIKE = re.compile(
    r"(?i)(\b(?:sk-|sk_|ghp_|gho_|ghs_|ghu_|github_pat_|xox[abp]-|bearer\s)|eyJ[A-Za-z0-9_-]{8,}|[A-Za-z0-9_\-+/=]{32,})"
)


class SubscriptionAccount(Contract):
    """The account a model CLI says it is signed in to (#610), read only from its documented status command
    (`claude auth status --json`, Codex app-server `account/read`). Never a credential: a value that reads like one
    fails validation, and the account is then left out."""

    email: str | None = Field(
        default=None,
        max_length=254,
        pattern=r"^[A-Za-z0-9._%+'-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}$",
    )
    plan: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9 _.+-]{0,39}$")
    org: str | None = Field(default=None, min_length=1, max_length=100)
    # "api_key": an API key signs the CLI in, so there is no plan usage.
    kind: Literal["subscription", "api_key"] | None = None
    checked_at: str | None = Field(default=None, max_length=50)

    @model_validator(mode="after")
    def _no_credentials(self):
        for value in (self.email, self.plan, self.org):
            if value and (TOKEN_LIKE.search(value) or any(ord(ch) < 32 for ch in value)):
                raise ValueError("account fields hold names, never credentials")
        return self

    @model_serializer(mode="wrap")
    def _set_fields(self, handler):
        return {k: v for k, v in handler(self).items() if v is not None}


def _account_or_none(value, handler):
    # An account that fails its checks is left out; the sign-in report it rides on still counts.
    try:
        return handler(value)
    except ValidationError:
        return None


Account = Annotated[SubscriptionAccount | None, WrapValidator(_account_or_none)]


class SubscriptionWeekly(Contract):
    used_percent: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    resets_at: str | None = Field(default=None, max_length=50)
    reported_at: str = Field(max_length=50)
    status: Literal["allowed", "allowed_warning", "rejected"] | None = None
    # Where the reading came from, as the runner tells it (runner-rs drive.rs, subscription_refresh.rs): "subscription" when a
    # turn ran on a company subscription (`subscription_id` is its id), "login" for the computer's own login (a background
    # read or a turn on it). Absent from a runner that predates this, which counts for no plan (model_subscriptions._plan_usage).
    origin: Literal["subscription", "login"] | None = None
    subscription_id: str | None = Field(default=None, max_length=80)
    attempt_id: ID | None = Field(default=None, exclude_if=lambda value: value is None)


# The computer's own login's usage window on its runtime row: one that fails its checks is left out, like the account.
UsageWindow = Annotated[SubscriptionWeekly | None, WrapValidator(_account_or_none)]


def _cut(limit):
    """A reported string longer than `limit` is cut, never refused: a refused report would hide the computer."""
    return BeforeValidator(lambda v: v[:limit] if isinstance(v, str) else v)


class GoalReadiness(Contract):
    goals: bool = False
    commands: list[SlashCommand] = Field(default_factory=list, max_length=30)

    @model_serializer(mode="wrap")
    def _reported_capabilities(self, handler):
        data = handler(self)
        for key in ("goals", "commands"):
            if key not in self.model_fields_set:
                data.pop(key, None)
        for key in ("account", "weekly", "five_hour", "model_weekly"):
            if key in data and data[key] is None:
                data.pop(key)
        return data


class ProfileReadiness(GoalReadiness):
    """One subscription profile on the runner: the provider login its bots share."""

    runtime: str = Field(default="", max_length=100)
    installed: bool = False
    authenticated: Literal["ready", "missing", "failed", "unknown"] = "unknown"
    version: str = Field(default="", max_length=100)
    models: list[ID] = Field(default_factory=list, max_length=50)
    controls: list[Literal["interrupt", "new-session"]] = Field(default_factory=list)
    detail: str = Field(default="", max_length=500)
    # Its turns on this runtime use the computer's own login (a profile that shares the operator's): one login, held
    # once (backend/login_holds.py canonical).
    shared_login: bool | None = None
    # Signed in, but its turns can't save a session (Muse Code's data folder): the folder and why, not a sign-in.
    data_problem: Annotated[str, _cut(500)] = ""


class HarnessReadiness(GoalReadiness):
    """One model CLI on the runner (runner-rs/harnesses/*.toml): what is installed and whether it can
    be kept current from Settings."""

    name: str = Field(default="", max_length=100)
    runtime: str = Field(default="", max_length=100)
    installed: bool = False
    version: str = Field(default="", max_length=100)
    # "tools": installed by the runner, so it can update it; "path": the person's own install.
    managed: bool = False
    source: Literal["tools", "path", ""] = ""
    pinned: bool = False
    pin: str = Field(default="", max_length=100)
    authenticated: Literal["ready", "missing", "failed", "unknown"] = "unknown"
    update_available: bool = False
    latest: str = Field(default="", max_length=100)
    wanted: bool = False
    state: Literal["idle", "installing", "updating", "queued", "failed"] = "idle"
    detail: str = Field(default="", max_length=500)


class RuntimeKey(Contract):
    name: str = Field(max_length=100, pattern=r"^[A-Z_][A-Z0-9_]*$")
    source: Literal["computer", "terminal", "shared"]


class RuntimeReadiness(GoalReadiness):
    installed: bool
    # "rejected": the provider refused the key or sign-in on a real turn (rejected_at, rejected_reason).
    authenticated: Literal["ready", "missing", "failed", "unknown", "rejected"] = "unknown"
    rejected_at: str = Field(default="", max_length=40)
    rejected_reason: str = Field(default="", max_length=300)
    credential_source: Literal["", "credentials", "computer"] = ""
    # Which key signs it in, when one does: the computer's own from the app ("computer"), one set on the computer
    # ("terminal"), or the company's shared key ("shared"). A name, never a value (runner-rs/src/signin.rs key_source).
    key: RuntimeKey | None = None
    version: str = Field(default="", max_length=100)
    models: list[ID] = Field(default_factory=list, max_length=50)
    controls: list[Literal["interrupt", "new-session"]] = Field(default_factory=list)
    detail: str = Field(default="", max_length=500)
    data_problem: Annotated[str, _cut(500)] = ""  # as ProfileReadiness
    # On a Docker runner: "own" when each turn on this tool runs as its own leased OS user, "bot" when its turns share
    # the bot user and can enter every bot's checkout (its sign-in is owner-only state; runner-rs/harnesses `isolated_user`).
    turn_user: Literal["", "own", "bot"] = ""
    # One machine may hold several subscriptions for the same runtime. The runtime row keeps
    # the profile that needs attention first; this is the per-profile breakdown behind it.
    profiles: dict[str, ProfileReadiness] = Field(default_factory=dict, max_length=50)
    shared_login: bool | None = None  # the one profile's row shown as the runtime's (ProfileReadiness)
    # The computer's own login's account, beside a ready sign-in. Shown only to an administrator or the
    # computer's operator (backend/views.py computer_details, /api/v2/operations).
    account: Account = None
    # The computer's own login's usage windows, as a named profile's (SubscriptionRuntime), for the same audience as
    # the account. Their resets are checked against each window's length when the heartbeat is stored.
    weekly: UsageWindow = None
    five_hour: UsageWindow = None
    # One model's own week from a turn (SubscriptionRuntime.model_weekly).
    model_weekly: UsageWindow = None


class McpReport(Contract):
    """The `mcp:` block of a tool as the runner reports it: the address, the transport and headers that hold only
    `${VAR}` placeholders (runner-rs/src/declared_access.rs). `status` is the runner's own cheap check of the server; it is
    `unchecked` until that has run, or when the credential it needs is not on the computer."""

    url: str = Field(min_length=1, max_length=500)
    transport: Literal["http", "sse"] = "http"
    headers: dict[Annotated[str, Field(max_length=64)], Annotated[str, Field(max_length=500)]] = Field(
        default_factory=dict, max_length=10
    )
    status: Literal["reachable", "auth_failed", "unreachable", "unchecked"] = "unchecked"


class ToolAccess(Contract):
    """One `access:` entry of a bot's employee.yaml as the runner reports it (runner-rs/src/declared_access.rs):
    names and verbs, never a value. `credential` is whether the variable is on the runner's computer."""

    service: str = Field(min_length=1, max_length=100)
    identity: str = Field(default="", max_length=300)
    mcp: McpReport | None = None
    can: list[Annotated[str, Field(max_length=40)]] = Field(default_factory=list, max_length=20)
    scope: dict[Annotated[str, Field(max_length=40)], str | list[Annotated[str, Field(max_length=100)]]] = Field(
        default_factory=dict, max_length=20
    )
    env: str = Field(default="", max_length=100)
    note: str = Field(default="", max_length=500)
    credential: Literal["present", "missing", "hub-vault", "not-declared"] = "not-declared"
    held: bool = False  # present, but kept by the computer rather than in a run (the Google key on Docker)
    problem: str = Field(default="", max_length=300)


class ToolRegister(Contract):
    """A tool a person registers for a bot (backend/bot_tools.py). Names and verbs only: `env` is the
    variable's name, and the server refuses a field that looks like a credential."""

    service: str = Field(min_length=1, max_length=100)
    identity: str = Field(default="", max_length=300)
    can: list[str] = Field(min_length=1, max_length=20)
    scope: dict[str, Any] = Field(default_factory=dict, max_length=20)
    # A remote MCP server: {url, transport: http|sse, headers: {Name: "Bearer ${ENV_NAME}"}} (clients/access_entry.py).
    mcp: dict[str, Any] | None = None
    env: str = Field(default="", max_length=100)
    note: str = Field(default="", max_length=500)
    title_prefix: str = Field(default="", max_length=100)
    dry_run: bool = False


class ToolUpdate(Contract):
    """A change to a tool a bot already declares (backend/bot_tools.py): only what is sent changes. `scope` keys
    are set one by one (an empty value takes a key off); `note` "" clears the note."""

    can: list[str] | None = Field(default=None, min_length=1, max_length=20)
    scope: dict[str, Any] | None = Field(default=None, max_length=20)
    note: str | None = Field(default=None, max_length=500)
    mcp: dict[str, Any] | None = None  # url, transport, headers: what is sent replaces that key of the tool's `mcp:`
    title_prefix: str = Field(default="", max_length=100)


class ToolGuideNeedWrite(Contract):
    tool: str = Field(min_length=1, max_length=61, pattern=r"^[a-z0-9][a-z0-9-]*$")
    level: Literal["read", "write"] = "read"


class ToolGuideWrite(Contract):
    """A Tools registry guide (backend/tool_guides.py): only what is sent changes; "" clears a field and the shipped
    guide's words show again. A built tool needs a summary and instructions. Never a credential value."""

    name: str | None = Field(default=None, max_length=80)
    origin: Literal["vendor", "built"] | None = None
    category: str | None = Field(default=None, max_length=40)
    summary: str | None = Field(default=None, max_length=200)
    instructions: str | None = Field(default=None, max_length=20000)
    guidance: str | None = Field(default=None, max_length=20000)
    commands: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,60}$")]] | None = Field(default=None, max_length=20)
    source: str | None = Field(default=None, max_length=500)
    needs: list[ToolGuideNeedWrite] | None = Field(default=None, max_length=20)


class BotToolGuideNote(Contract):
    """An agent's own list of tools (backend/tool_guides.py): what it uses this one for."""

    note: str = Field(default="", max_length=500)


class MailRequest(Contract):
    """What a bot's bot.yaml says of its mail, as its computer still reports it (runner-rs/src/declared_access.rs
    `mail_request`). Accepted and ignored: sending is the server's sending policy alone (backend/modules/channels/mail/email_sending.py)."""

    outbound_send: bool = False
    forward_to: list[Annotated[str, Field(max_length=320)]] = Field(default_factory=list, max_length=20)


class MailSettingsUpdate(Contract):
    """A person's change to a bot's mail sending (backend/modules/channels/mail/mail_settings.py): its sending policy mode. `forward_to` is
    accepted empty only, for older callers: forward targets are retired."""

    outbound_send: bool | None = None
    forward_to: list[Annotated[str, Field(max_length=320)]] | None = Field(default=None, max_length=20)


class BotReadiness(GoalReadiness):
    ready: bool
    burst_preparation: str | None = Field(default=None, max_length=64, exclude_if=lambda value: value is None)
    runtime: str = Field(default="", max_length=100)
    harness: str = Field(default="", max_length=100)
    model: str = Field(default="", max_length=200)
    # The runner's checkout path lets Health name the exact clone destination on that computer.
    repository: str = Field(default="", max_length=2000)
    repository_present: bool = False
    repository_revision: str = Field(default="", max_length=100)
    # Whether GitHub holds this checkout's history (it has an upstream). False means the only copy is on that
    # computer, so a move would strand the bot; None is a runner that does not say, or a bot with no checkout.
    published: bool | None = None
    configuration_valid: bool = False
    problems: list[str] = Field(default_factory=list, max_length=20)
    # Soft guidance that does not block claiming work (for example a long AGENTS.md).
    warnings: list[str] = Field(default_factory=list, max_length=20)
    # Runners before 0.5.4 reported the routines they read from a repository manifest. Routines
    # are the hub's own rows now (backend/routines.py); these are accepted and dropped.
    schedules: list | None = None
    schedule_error: str = Field(default="", max_length=500)
    routine_revisions: list[str] = Field(default_factory=list, max_length=100)
    routine_preparation_error: str = Field(default="", max_length=500)
    # The subscription profile this bot's turns run on, and that profile's own sign-in state.
    profile: str = Field(default="", max_length=100)
    sign_in: Literal["ready", "missing", "failed", "unknown"] = "unknown"
    data_problem: Annotated[str, _cut(500)] = ""  # its runtime row's (ProfileReadiness): a folder, not a sign-in
    # The bot's declared `access:`, for the Tools row on its page. A runner from before it omits it.
    tools: list[ToolAccess] = Field(default_factory=list, max_length=30)
    # What bot.yaml asks for its mail sending; omitted when it asks for nothing.
    mail_request: MailRequest | None = None


class DiskReadiness(Contract):
    total_bytes: int = Field(ge=1)
    free_bytes: int = Field(ge=0)


class DiskCleanupClass(Contract):
    # tmp, finished_task_cache, git or idle_session_worktree (runner-rs/src/disk_clean.rs Class)
    kind: str = Field(max_length=40)
    count: int = Field(ge=0)
    bytes: int = Field(ge=0)


class DiskCleanupReadiness(Contract):
    """The last clean-up the computer ran by itself on a low workspace volume (runner-rs/src/disk_clean.rs)."""

    at: str = Field(max_length=40)
    free_before_bytes: int = Field(ge=0)
    free_after_bytes: int = Field(ge=0)
    low_bytes: int = Field(ge=0)
    freed_bytes: int = Field(ge=0)
    classes: list[DiskCleanupClass] = Field(default_factory=list, max_length=10)
    still_low: StrictBool = False


# Bounds that keep Health's arithmetic finite: a count and a size no real computer reaches (8 EiB).
SESSION_WORKTREES_MOST = 1_000_000
SESSION_WORKTREE_BYTES_MOST = 2**63 - 1


class SessionWorktreesBot(Contract):
    """One bot's session worktrees on the computer: how many and their size on disk."""

    count: int = Field(ge=0, le=SESSION_WORKTREES_MOST)
    bytes: int = Field(ge=0, le=SESSION_WORKTREE_BYTES_MOST)


SESSION_WORKTREE_BOTS = 200


class SessionWorktreesReadiness(Contract):
    """Each bot's session worktrees (sessions/bot-<bot>/<task>) and their size, measured at `at`
    (runner-rs/src/session_sizes.rs), so Health shows a pile-up before the disk fills."""

    at: str = Field(max_length=40)
    bots: Annotated[
        # A bot id as the runner's session folders take it (runner-rs/src/sessions.rs slug_ok).
        dict[Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")], SessionWorktreesBot],
        BeforeValidator(lambda v: dict(list(v.items())[:SESSION_WORKTREE_BOTS]) if isinstance(v, dict) else v),
    ] = Field(default_factory=dict)


class ContainerExecReadiness(Contract):
    """A throwaway container start on the computer (runner-rs/src/readiness_extra.rs)."""

    ok: StrictBool
    seconds: float = Field(ge=0, le=3600, allow_inf_nan=False)
    error: Annotated[str, BeforeValidator(lambda v: v[:300] if isinstance(v, str) else v), Field(max_length=300)] = ""
    checked_at: str = Field(max_length=50)


class EngineReadiness(Contract):
    """Which runner engine the computer runs (runner_support/engine.py): the Rust runner and its build, or the Python one and why."""

    name: Literal["rust", "python"]
    build: str = Field(default="", max_length=64)
    note: Annotated[str, BeforeValidator(lambda v: v[:300] if isinstance(v, str) else v), Field(max_length=300)] = ""


class ScreenReadiness(Contract):
    """The computer's screen, when its owner turned it on there (backend/screen.py): its size, or why it cannot run."""

    available: StrictBool
    width: int | None = Field(default=None, ge=1, le=10000)
    height: int | None = Field(default=None, ge=1, le=10000)
    reason: Annotated[str, BeforeValidator(lambda v: v[:200] if isinstance(v, str) else v), Field(max_length=200)] = ""


AppState = Literal[
    "ready", "no_permission", "not_installed", "not_signed_in", "needs_foreground", "ui_changed", "no_driver", "error"
]
APP_STATES = AppState.__args__


# The retired desktop-app driver's readiness: today's runner never sends it, but a 0.6.x runner may
# (contracts/runner/releases/0.6.0), so it is accepted and ignored until 0.6.0 leaves the supported window.
class AppDriverApp(Contract):
    """One desktop app the computer's app driver could operate for a synced bot."""

    installed: StrictBool = False
    version: Annotated[str, _cut(100), Field(max_length=100)] = ""
    running: StrictBool = False
    signed_in: StrictBool = False
    background_ok: StrictBool = False
    ready: StrictBool = False
    # A state a newer driver names that this server does not know yet reads as `error`, not as a refused report.
    state: Annotated[AppState, BeforeValidator(lambda v: v if v in APP_STATES else "error")] = "error"
    detail: Annotated[str, _cut(300), Field(max_length=300)] = ""


APP_DRIVER_APPS = 10


class AppDriverReadiness(Contract):
    """The computer's desktop-app driver: whether macOS trusts it, and each app's state by app id (`grok`)."""

    trusted: StrictBool = False
    macos: Annotated[str, _cut(50), Field(max_length=50)] = ""
    detail: Annotated[str, _cut(300), Field(max_length=300)] = ""
    apps: Annotated[
        dict[Annotated[str, Field(pattern=r"^[a-z0-9_-]{1,40}$")], AppDriverApp],
        BeforeValidator(lambda v: dict(list(v.items())[:APP_DRIVER_APPS]) if isinstance(v, dict) else v),
    ] = Field(default_factory=dict)


class BrowserReadiness(Contract):
    """Google Chrome for website tools on this computer (runner-rs/src/browser/): found, its version, how many open."""

    chrome: StrictBool
    version: (
        Annotated[str, BeforeValidator(lambda v: v[:80] if isinstance(v, str) else v), Field(max_length=80)] | None
    ) = None
    open: int = Field(default=0, ge=0, le=100)


class StructuredReadiness(Contract):
    # Physical home of the computer's one login; present only after the computer_logins_v1 handshake.
    computer_profile: str | None = Field(default=None, max_length=80)
    worktrees: bool | None = None
    # Prepares a worktree reserved for a waiting task while its bot is idle (backend/worktree_waits.py).
    worktree_waits: bool | None = None
    worktree_recovery: bool | None = None
    schema_version: Literal[1] = 1
    disk: DiskReadiness | None = None
    # Sent once the computer has cleaned up a low disk by itself; an older server's 422 drops it for ten minutes.
    disk_cleanup: DiskCleanupReadiness | None = None
    # Each bot's session worktrees and their size; an older server's 422 drops it for ten minutes.
    session_worktrees: SessionWorktreesReadiness | None = None
    # Bots run as their own user here (runner-rs/src/isolation.rs), so a Tico model may run (backend/models_preset.py).
    isolated: bool | None = None
    relationship_lanes: bool | None = None
    # Not isolated, but a Tico cloud machine: one company's trust group, whose Tico models run on the runner's relay
    # alone (runner-rs/src/cloud_machine.rs). Sent only once the config answer says `readiness_trust`.
    trust: Literal["cloud_machine"] | None = None
    runtimes: dict[str, RuntimeReadiness] = Field(default_factory=dict)
    bots: dict[str, BotReadiness] = Field(default_factory=dict)
    harnesses: dict[str, HarnessReadiness] = Field(default_factory=dict, max_length=50)
    # A 0.6 computer's Google key is where its bots can read it; a newer one deletes the key (runner-rs/src/mail_retire.rs)
    mail_key: Literal["exposed"] | None = None
    shared_env: Literal[True] | None = None  # secrets/_shared.env holds keys every bot there receives
    container_exec: ContainerExecReadiness | None = None
    # A bot's GitHub App token asked GitHub who it is, and Playwright's Chromium started (runner-rs/src/readiness_extra.rs).
    github_auth: ContainerExecReadiness | None = None
    browser_launch: ContainerExecReadiness | None = None
    engine: EngineReadiness | None = None
    screen: ScreenReadiness | None = None
    appdriver: AppDriverReadiness | None = None  # retired: accepted from 0.6.x runners, read by nothing
    browser: BrowserReadiness | None = None
    # The runner's last WARN/ERROR-like log lines, for a support bundle a person chooses to send (backend/diagnostics.py).
    # Long lines are cut, never refused: a refused report would hide the computer (0.3.2 runners sent 301 characters).
    recent_errors: list[
        Annotated[str, BeforeValidator(lambda v: v[:300] if isinstance(v, str) else v), Field(max_length=300)]
    ] = Field(default_factory=list, max_length=50)

    @model_serializer(mode="wrap")
    def _without_empty_errors(self, handler):
        data = handler(self)
        if data.get("disk") is None:
            data.pop("disk", None)
        for field in (
            "disk_cleanup",
            "session_worktrees",
            "container_exec",
            "github_auth",
            "browser_launch",
            "engine",
            "screen",
            "appdriver",
            "browser",
        ):
            if data.get(field) is None:
                data.pop(field, None)
        if not data.get("recent_errors"):
            data.pop("recent_errors", None)  # a stored report keeps only what the runner sent
        return data


class RepositoryStatus(Contract):
    full_name: str
    state: Literal["cloned", "cloning", "failed", "disk_low", "removed"]
    last_fetch: str | None = None
    size_mb: float = Field(default=0, ge=0)
    error: str | None = None


class SubscriptionNameEdit(Contract):
    runner_id: ID
    profile: Slug
    display_name: str = Field(min_length=1, max_length=80)


class SubscriptionWeeklyEdit(Contract):
    runner_id: ID
    profile: Slug
    runtime: WeeklyRuntime
    used_percent: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    resets_at: str | None = Field(default=None, max_length=50)


class SubscriptionRuntime(Contract):
    signed_in: bool | None = None
    weekly: SubscriptionWeekly | None = None
    # The 5-hour usage window, when the provider reports one (#610).
    five_hour: SubscriptionWeekly | None = None
    # One model's own week, as a turn reports it (Claude's model-scoped weekly limit); no window length of its own.
    model_weekly: SubscriptionWeekly | None = None
    account: Account = None


class ComputerProfile(Contract):
    name: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=80)
    runtimes: dict[str, SubscriptionRuntime] = Field(default_factory=dict, max_length=20)


class WorktreeStatus(Contract):
    repo: str | None = Field(default=None, max_length=200)
    last_activity: float | None = Field(default=None, ge=0)
    link_id: str = Field(max_length=100)
    state: Literal["pending", "present", "missing", "removed", "unknown"]
    branch: str | None = Field(default=None, max_length=200)
    checkout_state: (
        Literal[
            "queued",
            "attached_pending",
            "initializing",
            "checkout_ready",
            "setup_running",
            "setup_failed",
            "ready",
            "legacy_present",
            "unverified",
        ]
        | None
    ) = None
    expected_head: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    checkout_target: str | None = Field(default=None, max_length=300)
    expected_base: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    ahead: int = Field(default=0, ge=0)
    behind: int = Field(default=0, ge=0)
    dirty_files: int = Field(default=0, ge=0)
    last_commit: str | None = Field(default=None, max_length=100)
    size_mb: float = Field(default=0, ge=0)
    error: str | None = Field(default=None, max_length=300)
    # The head the computer last copied to the checkout's wip/ branch, and why its latest copy failed (task #3448).
    backed_up: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    backup_error: str | None = Field(default=None, max_length=300)
    # The record's `updated_at` stamp this report was built from; a report older than the record is stale.
    record_updated: str | None = Field(default=None, max_length=40)


class RunnerPanic(Contract):
    # Its file in the runner's crate (`src/runner.rs`), or empty for a panic in a dependency; never its message.
    file: str = Field(default="", max_length=200)
    line: int = Field(default=0, ge=0, le=1_000_000)


class RunnerErrors(Contract):
    version: str = Field(default="", max_length=100)
    panics: list[RunnerPanic] = Field(default_factory=list, max_length=20)


class Heartbeat(Contract):
    worktrees: list[WorktreeStatus] | None = Field(default=None, max_length=1000)
    profiles: (
        Annotated[list[Any], BeforeValidator(lambda value: value[:100] if isinstance(value, list) else value)] | None
    ) = None
    repositories: list[RepositoryStatus] | None = None
    version: str = Field(max_length=100)
    platform: str = Field(max_length=100)
    device_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    capacity: int = Field(default=4, ge=1, le=256)
    # The assignment_* values name the retired temporary assignments (#420), and memory_tidy_packets_v1 and
    # memory_tidy_keep_v1 the retired Nightly memory tidy pilot: today's runner sends neither, but the 0.6.x runners
    # (contracts/runner/releases/0.6.0) do, so they are accepted and ignored until 0.6.0 leaves the supported window
    # (docs/runner-wire-contract.md).
    capabilities: list[
        Literal[
            "assignment_instances_v1",
            "assignment_cleanup_v1",
            "task_lanes_v1",
            "task_lanes_v2",
            "session_roots_v1",
            "task_goals_v1",
            "screen_v1",
            "model_sign_out_v1",
            "model_keys_v1",
            "model_switch_type_v1",
            "model_remove_v1",
            "model_switch_to_key_v1",
            "computer_logins_v1",
            "capacity_continue_v1",
            "fork_session_v1",
            "fresh_session_v1",
            "source_continue_v1",
            "turns_at_once_v1",
            "private_lanes_v1",
            "model_subscriptions_v1",
            "attempt_credentials_v1",
            "burst_preparation_v1",
            "burst_lease_v1",
            "plan_usage_v1",
            "browser_exit_v1",
            "model_exit_v1",
            "model_exit_claude_v1",
            "model_exit_codex_v1",
            "model_subscription_activation_v1",
            "model_connect_v1",
            "claude_login_v1",  # full Claude logins: their turns, refreshes and usage reads (backend/claude_login.py)
            "threads_v1",
            "voice_sessions_v1",
            "voice_session_resume_v1",
            "voice_inputs_v1",
            "memory_tidy_packets_v1",
            "harness_allocation_v1",
            "make_page",
            "memory_tidy_keep_v1",
            "browser_v1",  # website tools' browser commands (backend/browser_commands.py)
            "plan_switch_resume_v1",  # a Claude thread resumes on the plan a set moves to (backend/model_subscriptions.py)
            "push_hints_v1",  # a push to a bot's repository is told to its computer at once (backend/github.py tell_pushed)
            "relay_hints_v1",  # importer and Gateway changes are told to its computer (backend/events.py RELAY_HINTS)
            "antigravity_plan_v1",  # Antigravity plans on a runner that ran agy headless (0.6.250 to 0.6.253)
            "antigravity_acp_v1",  # Antigravity plans: Connect, install and turns over ACP (backend/model_subscriptions.py)
        ]
    ] = Field(default_factory=list, max_length=40)
    # The bool map remains accepted during runner rollout. The server normalizes both
    # shapes before storing them, so every read path sees one structured document.
    readiness: StructuredReadiness | dict[str, bool] = Field(default_factory=dict)
    # Actual AGENTS.md text for assigned personal inbox bots, read from their runner checkout.
    mail_agent_instructions: dict[str, str] = Field(default_factory=dict, max_length=20)
    # Changed AGENTS.md files for assigned bots. The runner sends each file on first heartbeat
    # and when it changes; the server keeps the last published copy for Messaging.
    agent_instructions: dict[str, str] = Field(default_factory=dict, max_length=100)
    # The runner's own checkout against origin/main (runner-rs/src/follow.rs), #492.
    checkout: "Checkout | None" = None
    # Which release the runner is on and how its self-update stands (backend/runner_versions.py).
    release: str | None = Field(default=None, max_length=100)
    # The commit it runs: an image's release-manifest.json, else its checkout's HEAD; "" when it cannot say.
    commit: str | None = Field(default=None, pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})?$")
    kind: Literal["mac", "linux", "docker"] | None = None
    # Which package started it: "runner" when its cloud machine's boot unit still names the deleted runner/ package (it
    # cannot boot again) or an older release says so, else "runner_support". Sent once runners/desired says
    # runner_entry; None from an older runner.
    entry: Literal["runner", "runner_support"] | None = None
    update: "RunnerUpdate | None" = None
    # A restart a person asked for that has not happened yet (runner-rs runner.rs): sent until the runner restarts.
    restart: "RunnerRestart | None" = None


class RunnerRestart(Contract):
    since: str = Field(max_length=40)


class RunnerUpdate(Contract):
    running: int | None = Field(default=None, ge=0, le=256)
    handed_back: int | None = Field(default=None, ge=0, le=100_000)
    state: Literal["idle", "waiting", "updating", "failed", "rolled_back", "pinned", "blocked"]
    target: str = Field(default="", max_length=100)
    error: str = Field(default="", max_length=300)


class Checkout(Contract):
    head: str = Field(pattern=r"^[0-9a-f]{40}$")
    running: str = Field(pattern=r"^[0-9a-f]{40}$")
    ahead: int = Field(ge=0, le=100_000)
    behind: int = Field(ge=0, le=100_000)
    checked_at: str = Field(max_length=40)
    # Why the runner is not updating itself (runner-rs/src/follow.rs), when it is behind.
    blocked: str | None = Field(default=None, max_length=300)


Heartbeat.model_rebuild()


class RunnerMemberBots(Contract):
    accepts: bool


class RunnerGatewayFallback(Contract):
    on: bool


class RunnerLabel(Contract):
    # Trimmed first (Contract strips), then 1 to 100 characters on one line.
    label: StrictStr = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[^\x00-\x1f\x7f]+$",
        description="The computer's name, as Settings > Computers shows it.",
    )


class RunnerTurnsAtOnce(Contract):
    # Required: an omitted field is a 422, not a null that would silently set automatic. Null itself clears it.
    turns_at_once: int | None = Field(
        ...,
        ge=1,
        le=256,
        strict=True,
        description="Most turns this computer runs at once. Null is automatic: its own capacity.",
    )


class Assignment(Contract):
    runner_id: ID
    expected_generation: int = Field(ge=0)
    on_behalf_of: ID | None = None
    pinned: bool | None = Field(default=None, exclude_if=lambda value: value is None)


class AgentPairingCreate(Contract):
    """A Hermes or OpenClaw profile asking to be paired with a bot (backend/agents.py). No sign-in: what it says is only
    shown to the person who approves the code. A newer connector's extra fields are ignored."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    profile: str = Field(default="", max_length=100)
    harness: Literal["hermes", "openclaw"] = "hermes"
    host: str = Field(default="", max_length=100)
    version: str = Field(default="", max_length=100)


class AgentPairingApprove(Contract):
    code: str = Field(min_length=4, max_length=20)
    bot: ID


class AgentPairingDecline(Contract):
    code: str = Field(min_length=4, max_length=20)


class AgentHeartbeat(Contract):
    """What an external agent (a Hermes profile) says about itself when it reports in.
    Nothing here is trusted for authorization; it is what the bot page shows."""

    version: str = Field(default="", max_length=100)
    platform: str = Field(default="", max_length=100)
    model: str = Field(default="", max_length=200)
    provider: str = Field(default="", max_length=100)
    profile: str = Field(default="", max_length=100)
    detail: str = Field(default="", max_length=500)
    tools: list[ToolRegister] | None = None


class SettingsUndo(Contract):
    expected_revision: int = Field(ge=1)


class GatewayConnectionSave(Contract):
    """The Tico AI Gateway connection (backend/gateway_connection.py): a new key, or none to keep the saved one, and
    the Gateway's URL ('' for Tico's). `expected_revision` is the revision the editor read. `credentials` answers a
    move to another service while a key is saved (backend/destinations.py): "keep" sends the saved key to the new
    address, "clear" drops it in the same save."""

    key: SecretStr | None = None
    url: str = Field(default="", max_length=300)
    expected_revision: int = Field(default=0, ge=0)
    credentials: str = Field(default="", max_length=10)


class ProvidersUpdate(Contract):
    """The owner's AI provider choice. `expected_revision` is the revision the editor read."""

    enabled: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(max_length=10)
    runtime: str = Field(default="", max_length=40)
    model: str = Field(default="", max_length=100)
    expected_revision: int = Field(default=0, ge=0)
    # Run a limited bot's turn on another signed-in provider when it names no fallback; None keeps the saved value.
    auto_fallback: bool | None = None
    # What review and check subtasks run on, best first (`runtime` or `runtime:model`); None keeps the saved order,
    # [] follows the enabled providers' order.
    check_models: list[Annotated[str, Field(min_length=1, max_length=140)]] | None = Field(default=None, max_length=10)
    # The models choice (backend/models_preset.py): one of its four, '' for none; None keeps the saved one.
    preset: str | None = Field(default=None, max_length=40)
    # The model live-meeting replies run on: '' for the bot's own model; None keeps the saved one.
    meeting_model: str | None = Field(default=None, max_length=100)


class GatewaySearch(Contract):
    query: str = Field(min_length=1, max_length=500)
    max_results: int = Field(default=5, ge=1, le=10)


class GatewayFetch(Contract):
    url: str = Field(min_length=1, max_length=2000, pattern=r"^https?://")
    max_tokens: int = Field(default=10000, ge=1000, le=50000)


class GatewayDigest(Contract):
    items: list[dict] = Field(
        min_length=1, max_length=300
    )  # {id, title, text, url, source, at}, checked by the Gateway
    focus: str | None = Field(default=None, max_length=500)
    style: Literal["brief", "full"] = "brief"


class GatewayImage(Contract):
    # tico-images-1.0 (the default, and what an install that has not updated sends) takes a category; the lineup 3 ids
    # take one choice each: tico-images-low none, tico-images-high a category, tico-svg a quality. HQ checks the rest.
    model: Literal["tico-images-1.0", "tico-images-low", "tico-images-high", "tico-svg"] = "tico-images-1.0"
    prompt: str = Field(min_length=1, max_length=4000)
    category: Literal["storyboard", "photo", "character", "graphic"] | None = None
    quality: Literal["standard", "pro"] | None = None
    images: list[str] = Field(default_factory=list, max_length=4)  # base64 data URLs, checked by the Gateway
    size: str | None = Field(default=None, max_length=20)
    count: int = Field(default=1, ge=1, le=4)

    @model_validator(mode="after")
    def one_choice_for_the_model(self):
        chosen = {"category": self.category, "quality": self.quality}
        if self.model == "tico-images-1.0" and (self.category is None or self.quality is not None):
            raise ValueError("tico-images-1.0 takes a category")
        if self.model == "tico-images-low" and any(chosen.values()):
            raise ValueError("tico-images-low takes no category or quality")
        if self.model == "tico-images-high" and (self.quality is not None or self.category == "storyboard"):
            raise ValueError("tico-images-high takes a photo, graphic or character")
        if self.model == "tico-svg" and (self.category is not None or self.images or self.size):
            raise ValueError("tico-svg takes a quality, no references or size")
        return self


class GatewayVideo(Contract):
    prompt: str = Field(min_length=1, max_length=4000)
    seconds: int = Field(default=8, ge=3, le=15)
    resolution: Literal["360p", "720p", "1080p", "4k"] = "720p"
    aspect: Literal["16:9", "9:16"] = "16:9"
    audio: bool = True
    first_frame: str | None = Field(default=None, max_length=3_000_000)  # a base64 data URL, checked by the Gateway
    last_frame: str | None = Field(default=None, max_length=3_000_000)
    shot: str | None = Field(default=None, max_length=80)  # its name: one charge per shot (backend/paid_renders.py)

    @model_validator(mode="after")
    def frames_are_pictures(self):
        for frame in (self.first_frame, self.last_frame):
            if frame is not None and not frame.startswith(("data:image/png;base64,", "data:image/jpeg;base64,")):
                raise ValueError("a frame is a PNG or JPEG data URL")
        return self


class GatewayData(Contract):
    """A data service's request: `op` and that op's fields, passed to the Gateway, which checks each field and refuses
    an unknown one with its name. Only its size is checked here (HQ's own limit)."""

    model_config = ConfigDict(extra="allow", defer_build=True)
    op: str | None = Field(default=None, max_length=40)

    @model_validator(mode="after")
    def within_the_gateways_limit(self):
        if len(json.dumps(self.model_dump(exclude_unset=True))) > 64 * 1024:
            raise ValueError("the request is over 64 KB")
        return self


class ShotsReconcile(Contract):
    """The paid shots to mark reconciled: their keys, as the task's wait shows them; required and never empty."""

    shots: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(min_length=1, max_length=50)


class SystemUpdate(Contract):
    version: str = Field(min_length=1, max_length=64)


class UsageCount(Contract):
    enabled: bool


class SuggestionSettings(Contract):
    share_stats_for_suggestions: StrictBool | None = None
    report_suggestion_outcomes: StrictBool | None = None


class StrategyBotChecks(Contract):
    on: bool


class StrategyBotLevel(Contract):
    level: Literal[1, 2, 3]


# One change in a decision the Strategy Owner makes alone at level 3 (backend/strategy_acts.py).
class StrategyBotChange(Contract):
    do: Literal["create", "reorder", "reassign", "close"]
    task_id: str | None = Field(default=None, max_length=100)
    owner: str | None = Field(default=None, max_length=200)
    title: str | None = Field(default=None, max_length=300)
    body: str | None = Field(default=None, max_length=8000)
    note: str | None = Field(default=None, max_length=1000)


class StrategyBotDecision(Contract):
    reason: str = Field(min_length=1, max_length=1000)
    goal_id: str | None = Field(default=None, max_length=100)
    changes: list[StrategyBotChange] = Field(min_length=1, max_length=10)


class UsageCountNotice(Contract):
    state: Literal["shown", "dismissed"]


# The org builder's departments (templates/groups.yaml, backend/recruit_rank.py DEPARTMENT_IDS).
Department = Literal["sales", "marketing", "support", "finance", "operations", "legal", "hr", "product", "engineering"]


class OnboardingNames(Contract):
    """What this company calls itself, its app, and the assistant people talk to."""

    company_name: str = Field(default="", max_length=100)
    app_name: str = Field(default="", max_length=100)
    assistant_name: str = Field(default="", max_length=100)
    # The owner's own name, saved on their roster entry; blank leaves it as it is.
    owner_name: str = Field(default="", max_length=100)
    # The team's email domain, for a team whose owner uses public mail: members may add coworkers at it.
    team_domain: str = Field(default="", max_length=100)
    # The team's website, from setup's first step: the research job reads it and the Librarian's market task names it.
    website: str = Field(default="", max_length=300)


def _places_rule(places):
    """Where the company serves, held to the company file's rule (draft.regions), so a place reads the same in a file,
    on the setup page and here."""
    from .company_file import draft as company_draft  # local: keeps company_file out of the selector's fan-in

    return company_draft.regions(places, "regions")


class OnboardingAnswers(Contract):
    """The interview behind the recommendations. Free text is shown to a person, never parsed."""

    what_we_do: str = Field(default="", max_length=2000)
    customers: Literal["businesses", "consumers", "both", ""] = ""
    team_size: str = Field(default="", max_length=40)
    work_arrives: list[WorkArrival] = Field(default_factory=list, max_length=8)
    repetitive_work: str = Field(default="", max_length=2000)
    # Setup's first step: what the team is building, in the owner's one line, or a new idea in a few sentences.
    building: str = Field(default="", max_length=4000)
    # Accepted from older clients, discarded rather than stored or enforced.
    never_without_person: list[str] = Field(default_factory=list, exclude=True)
    # The wizard no longer asks `pains`, `pains_text` or `tools`; they are still accepted, kept as sent
    # and never read.
    pains: list[Annotated[str, Field(min_length=1, max_length=160)]] = Field(default_factory=list, max_length=8)
    pains_text: str = Field(default="", max_length=1000)
    tools: list[Literal["mail", "chat", "crm", "github", "meetings", "docs"]] = Field(
        default_factory=list, max_length=6
    )
    software_product: Literal["yes", "no", ""] = ""
    # The org builder: the departments chosen, in order, and the one-line answer to each department's question.
    departments: list[Department] = Field(default_factory=list, max_length=9)
    briefings: dict[Department, Annotated[str, Field(max_length=500)]] = Field(default_factory=dict, max_length=9)
    # Where the company serves (a company file's company.regions): free text, 0..12 places, each 1..60 characters.
    regions: Annotated[list[str], AfterValidator(_places_rule)] = Field(default_factory=list, max_length=12)
    # The default chart's teams switched off on setup's Your team step, by name ("Growth"); the rest are created.
    teams_off: list[Annotated[str, Field(min_length=1, max_length=60)]] = Field(default_factory=list, max_length=20)
    # The first job picked on the Your team step's "Start with" line (company_import.FIRST_JOBS): its one seat is the
    # default chart's only live seat that is not a built-in. "" is none picked: every live seat of the chart is live.
    # "none": no seat is live; Tico hires once the owner has said what winning looks like (the app's first run).
    first_job: Literal["plan", "grow", "customers", "legal", "none", ""] = ""


class OnboardingSelection(Contract):
    """One bot the person chose: which template builds it, and what they named and told it."""

    template: str = Field(min_length=1, max_length=80)
    display_name: str = Field(min_length=1, max_length=100)
    instructions: str = Field(default="", max_length=INSTRUCTIONS_MAX)
    # Who it reports to: `human:<id>` or a bot slug. Empty is the company owner.
    reports_to: str = Field(default="", max_length=120)


class OnboardingDraft(Contract):
    names: OnboardingNames = Field(default_factory=OnboardingNames)
    answers: OnboardingAnswers = Field(default_factory=OnboardingAnswers)
    selected: dict[Slug, OnboardingSelection] = Field(
        default_factory=dict, max_length=300
    )  # the chart's 300-seat guard


class SetupComplete(Contract):
    """The owner's finish. `hand_off`: the first run in the app ends with the owner's "Set up my company." to their
    Assistant, written with the finish, so Tico takes the setup over in its chat (Onboarding.complete)."""

    hand_off: bool = False


class OnboardingCompanyFile(Contract):
    # Any file the reader takes (company_file/yamlfile.py FILE_CHARS); backend/app.py lets its request through.
    company_yaml: str = Field(min_length=1, max_length=4000000)


class OnboardingCompanyImport(OnboardingCompanyFile):
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class OnboardingInvite(Contract):
    """The email for a person the company file from setup names; Invite adds them and sends the invite. Empty once
    they are on the roster: Invite then sends to the address they were added with."""

    email: str = Field(default="", max_length=320)


class Recruit(Contract):
    """One department's answer in the org builder, asking which bots to suggest. `share` is the person's own toggle on
    the card ("Suggestions from Tico HQ"); the server sends the answer only when it is on and the install allows it."""

    department: Department
    briefing: str = Field(default="", max_length=500)
    share: bool = False


class Claim(Contract):
    # Opt in only after the heartbeat advertises this protocol; old workers keep their delivery leases.
    start_places: bool = False
    # Bots the runner takes no work for at all (maintenance, or a runner without lanes that is busy).
    busy_bots: list[ID] | None = Field(default=None, max_length=32)
    # Lanes the runner is already running, each "bot|lane" (clients/sessions.py lane), when it runs lanes.
    busy_lanes: list[Annotated[str, Field(min_length=3, max_length=256)]] | None = Field(default=None, max_length=256)
    bot: ID | None = None
    # The runner puts next-run tasks in its prompt. One that does not say so is never handed
    # any, so they wait for it rather than being marked carried and never read.
    next_run: bool = False


class LoadSnapshot(Contract):
    at: float = Field(ge=0, allow_inf_nan=False)
    cpu_pct: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    mem_pct: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    running_turns: int = Field(ge=0, le=10_000)


class StartPlace(Contract):
    # A real process allocated to this turn stays admitted even if its own memory raises the computer's load.
    harness_allocated: bool = False
    # The reasons runner-rs reports while a claimed turn gives its computer place back (execute.rs wait_before_start).
    waiting: str = Field(
        default="",
        max_length=40,
        pattern=r"^(?:|shared login|pre-start requirements|Docker turn user|computer busy: memory (?:100|[1-9]?[0-9])%)$",
    )


class Started(Contract):
    thread_id: ID
    harness_allocated: bool = False
    load_snapshot: LoadSnapshot | None = None


class SourceContinuation(Contract):
    # A source-stopped side session belongs to this job, never the primary conversation session.
    thread_id: str = Field(min_length=1, max_length=1000)
    runtime: str = Field(min_length=1, max_length=80)
    harness: str = Field(min_length=1, max_length=80)
    model: str = Field(default="", max_length=200)
    reasoning_effort: str = Field(default="", max_length=80)
    profile: str = Field(default="", max_length=80)
    epoch: tuple[str, int] | None = None


class AttemptThread(Contract):
    thread_id: ID
    source_pending: bool = False
    source_continuation: SourceContinuation | None = None


class FailedTool(Contract):
    """A tool call that failed in a run, as its runner scrubbed it (runner-rs run_diagnostics.rs failed_tool)."""

    item_id: str = Field(max_length=200)
    tool: str = Field(default="", max_length=200)
    command: str = Field(default="", max_length=4000)
    exit_code: int | None = None
    output_tail: str = Field(default="", max_length=8192)


class AttemptStderr(Contract):
    """A run's bounded diagnostics: its harness's stderr tail, its failed tool calls, or both."""

    tail: str | None = Field(default=None, max_length=65536)
    failed_tools: list[FailedTool] = Field(default_factory=list, max_length=20)


class Event(Contract):
    seq: int = Field(ge=1)
    kind: Literal["delta", "message", "tokens", "status", "error", "tool", "diagnostic", "goal"]
    payload: dict


class EventBatch(Contract):
    events: list[Event] = Field(min_length=1, max_length=100)


class BackgroundCommand(Contract):
    description: str = Field(default="", max_length=300)
    exit: int | None = Field(default=None, ge=-255, le=255)
    killed: bool = False
    ci_watch: dict[str, int] | None = None
    tail: str = Field(default="", max_length=2000)


class BackgroundDone(Contract):
    """The commands a Claude turn left running when it ended on its wait, all ended (runner-rs/src/afterwatch.rs)."""

    commands: list[BackgroundCommand] = Field(min_length=1, max_length=20)


class LateReply(Contract):
    """What a kept Antigravity process said after its attempt's turn ended: its reply, and the permissions it asked for
    then, held for the next turn to give (runner-rs/src/hosts/antigravity.rs `between`, afterwatch.rs `late_reply`)."""

    text: str = Field(default="", max_length=8000)
    asked: list[Annotated[str, Field(max_length=300)]] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def said_something(self):
        if not self.text.strip() and not any(a.strip() for a in self.asked):
            raise ValueError("A late reply carries its text or what it asked")
        return self


class StreamCapture(Contract):
    """A run's raw provider stream, one JSON record per line (runner-rs/src/capture.rs)."""

    provider: str = Field(min_length=1, max_length=40)
    frames: str = Field(min_length=1, max_length=5_200_000)
    truncated: bool = False
    dropped_bytes: int = Field(default=0, ge=0, le=10**12)


class RunFailure(Contract):
    """What kind of failure ended the turn, as the harness's own fields showed it (runner-rs/src/hosts/failure.rs,
    feature `run_failure`): it decides over the words of its error. `retryable` false is a request that fails the same
    way again (an HTTP 413, an unsupported CLI version, a lost sign-in); `capacity` a busy model rather than the login's
    quota."""

    kind: Literal["usage_limit", "provider_error", "transport_error", "permission_error", "validation_error"]
    code: str | None = Field(default=None, max_length=80)
    retryable: bool | None = None
    capacity: bool = False


class AuthRejected(Contract):
    runtime: str = Field(max_length=100)
    reason: str = Field(default="", max_length=300)


RequestTokens = Annotated[int, Field(ge=0, le=10**9)]
# A request's three counts, and from a runner that can tell, whether it was the bot's own request (1) or a subagent's (0).
RequestUsage = (
    tuple[RequestTokens, RequestTokens, RequestTokens]
    | tuple[RequestTokens, RequestTokens, RequestTokens, Literal[0, 1]]
)


class RunUsagePart(Contract):
    """What a run spent, as its runner counted it: uncached input, cached input and output tokens.
    `cache_write_tokens` is the input written to the prompt cache, apart from `input_tokens` (0 from a runtime that
    writes none); None from a runner too old to send it, whose `input_tokens` still count cache writes.
    `cache_write_1h_tokens` is the part of `cache_write_tokens` written with the 1-hour TTL (Claude's
    `usage.cache_creation.ephemeral_1h_input_tokens`), the rest being 5-minute ones; None when the runner does not know
    the split (an older runner, or a harness that reports none), and the server then guesses it from the sign-in
    (execution.cache_write_split).
    `requests` is the same three per model request, sent when the runner saw every request, so a model whose
    long prompts cost more (providers.LONG_PROMPT) is priced request by request. A fourth count, when the runner
    sends one, marks the bot's own requests (1) from its subagents' (0): the newest of its own is the session's
    context size (`attempts.prompt_tokens`)."""

    input_tokens: int = Field(default=0, ge=0, le=10**12)
    cached_tokens: int = Field(default=0, ge=0, le=10**12)
    cache_write_tokens: int | None = Field(default=None, ge=0, le=10**12)
    cache_write_1h_tokens: int | None = Field(default=None, ge=0, le=10**12)
    output_tokens: int = Field(default=0, ge=0, le=10**12)
    requests: list[RequestUsage] | None = Field(default=None, max_length=2000)
    model: str = Field(default="", max_length=120)
    runtime: str = Field(default="", max_length=60)
    profile_used: str | None = Field(default=None, max_length=80)
    harness: str = Field(default="", max_length=60)
    effort: str = Field(default="", max_length=60)
    billing: Literal["api", "subscription"] = "api"  # `subscription`: a ChatGPT or Claude sign-in, not a key


class RunUsage(RunUsagePart):
    segments: list[RunUsagePart] = Field(default_factory=list, max_length=2)


class UsageLimit(Contract):
    per_30m_usd: float | None = None
    hourly_usd: float | None = None
    daily_usd: float | None = None
    weekly_usd: float | None = None
    monthly_usd: float | None = None


class UsageDefault(UsageLimit):
    count_subscription: bool = True


class QueuePurge(Contract):
    """`company`, or `group:<id>` for that group and the groups nested under it."""

    scope: str = Field(default="company", max_length=200)


class SubscriptionUnavailable(Contract):
    profile: str = Field(min_length=1, max_length=80)
    runtime: str = Field(max_length=80)
    problem: str = Field(min_length=1, max_length=500)


class RunPush(Contract):
    path: str = Field(min_length=1, max_length=1000)  # the worktree, as its task link records it
    count: int = Field(ge=1, le=1000)


class RunRotation(Contract):
    reason: Literal["tokens", "turns"]  # which of the bot's limits the old session reached (runner-rs/src/rotate.rs)
    tokens: int = Field(ge=0)  # input tokens of the old session's newest turn
    turns: int = Field(ge=0)  # its turns on that computer
    limit: int = Field(ge=0)  # the limit it reached, in the unit of `reason`


class RunSession(Contract):
    """Whether the run continued its provider session or started a new one, and why (runner-rs/src/sessions.rs).
    `why` is one of backend/run_triggers.py SESSION_WHY for a runner of this release; a newer runner may send another,
    short one, which is kept as it is."""

    kind: Literal["resumed", "new"]
    why: str | None = Field(default=None, max_length=60)
    detail: str | None = Field(default=None, max_length=500)


class RunNotes(Contract):
    """What the turn's prompt did with each notes list its claim offered (backend/pipeline_notes.py, runner-rs/src/prompt.rs
    notes_sent): `given` in full, `held` left out because the session already holds it, `retracted` an earlier list
    said to no longer apply. A list neither offered nor retracted is left out."""

    pipeline: Literal["given", "held", "retracted"] | None = None
    stage: Literal["given", "held", "retracted"] | None = None


class RunTimings(Contract):
    """Where a turn's time went on its computer, up to its result (runner-rs/src/flight.rs timings, feature
    `run_timings`): when the runner claimed it on its own clock (Unix seconds), each mark's milliseconds since then, and
    the size of the session it resumed; `first_text` among the marks is its first words of reply. With feature
    `run_timings_turn`, how many model requests it made (when the harness counts them) and whether it ran warm, on a
    harness process an earlier turn left running. The completion adds the server's own (backend/performance.py
    note_timings)."""

    claimed_at: float = Field(ge=0)
    phases: dict[Annotated[str, Field(max_length=40)], Annotated[int, Field(ge=0, le=10**9)]] = Field(max_length=40)
    transcript_bytes: int | None = Field(default=None, ge=0)
    model_calls: int | None = Field(default=None, ge=0, le=10**6)
    warm: bool | None = None


class Completion(Contract):
    load_snapshot: LoadSnapshot | None = None
    subscription_unavailable: SubscriptionUnavailable | None = None
    profile_used: str | None = Field(default=None, max_length=80)
    outcome: Literal["completed", "failed", "interrupted"]
    burst_checkout: Literal["mismatch", "unpublished"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    text: str = Field(default="", max_length=200_000)
    # The message this reply goes under when it answers one in a sub-thread (docs/threads.md). Declared so a runner that
    # sends it is not refused: Completion forbids fields it does not know.
    parent_message_id: ID | None = None
    last_seq: int = Field(ge=0)
    tokens_in: int | None = Field(default=None, ge=0)
    tokens_out: int | None = Field(default=None, ge=0)
    limited: bool = False  # the local runtime refused the turn on a subscription usage limit
    # When the provider said that limit lifts (its own reset time); work resumes then instead of after a default wait.
    limit_resets_at: str | None = Field(default=None, max_length=40)
    retryable: bool = False  # the runtime could not renew its sign-in; the turn never started
    # The turn gave its place up for an update (runner-rs/src/drain.rs): its job goes back in the queue to continue,
    # neither answered nor held for review.
    yielded: bool = False
    # The model was at capacity after the turn acted, and the runner kept its thread: the job continues that thread
    # after the capacity hold instead of being held for review (backend/execution.py capacity_continuation).
    continues: bool = False
    source_continuation: SourceContinuation | None = None
    fallback: str | None = Field(default=None, max_length=80)  # harness that actually ran the turn
    primary_limited: bool = (
        False  # the bot's own runtime hit its usage limit and the company's default `fallback` ran the turn
    )
    primary_held: bool = False  # the claim held the bot's own login (config `primary_held`): the runner never tried it
    auth_rejected: AuthRejected | None = None  # the provider refused this computer's key or sign-in
    failure: RunFailure | None = None  # feature `run_failure`: the typed failure, over its error's words
    usage: RunUsage | None = None  # the run's token counts and the model that ran it
    # Inputs this run took from `attempts/{aid}/inputs` but never gave the runtime (the turn ended between
    # the poll and the steer). They go back to the queue whatever the outcome, not settled with the run.
    undelivered: list[ID] = Field(default_factory=list, max_length=100)
    # Git pushes the run made from its task's worktrees (runner-rs/src/worktrees.rs pushes): writes Tico sees no
    # other way. Counted in its `writes` (backend/run_triggers.py).
    pushes: list[RunPush] = Field(default_factory=list, max_length=50)
    # The run started a fresh provider session because the bot's last one had grown past its limit (token saving).
    # Older runners only: sessions are not rotated for size any more, and a current runner sends `session` instead.
    rotated: RunRotation | None = None
    # Whether the run resumed the thread's session or started a new one, and why (feature `run_session`).
    session: RunSession | None = None
    # What the prompt did with the task's notes lists (feature `run_notes`): how anyone checks they reached the bot.
    notes: RunNotes | None = None
    timings: RunTimings | None = None  # feature `run_timings`


class Retry(Contract):
    acknowledge_uncertain_effects: bool
    fresh_session: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Release a held Burst session and retry on Base after reviewing effects and recovering any checkout changes.",
    )


class RetryJobResult(Contract):
    job_id: ID
    state: Literal["queued"]


class ReconcileJob(Contract):
    run_id: ID
    decision: Literal["resume", "dismiss"]
    note: str = Field(min_length=20, max_length=4000)
    acknowledge_uncertain_effects: bool


class Adopt(Contract):
    bot: ID
    expected_generation: int = Field(ge=0)


class BotControl(Contract):
    """`scope` limits the bot's claims to `task_id` and its direct subtasks, leaving the rest of its queue untouched;
    `unscope` lifts that limit. Neither pauses, resumes or starts anything."""

    action: Literal["drain", "resume", "pause", "scope", "unscope"]
    expected_revision: int = Field(ge=1)
    task_id: str | None = Field(None, max_length=200)


class BotPlace(Contract):
    """Put a bot on a computer: the one named (its label or id), or the best one that takes it."""

    computer: str = Field(default="", max_length=200)


class BotGoLive(Contract):
    """Place it if it has no computer, activate it, and start its setup with the person."""

    computer: str = Field(default="", max_length=200)
    setup: bool = True


class Empty(Contract):
    pass


class SystemRoutineUpdate(Contract):
    """One system routine's switch, schedule preset or daily time (backend/system_routines.py); only what is sent
    changes."""

    on: bool | None = None
    preset: Literal["15m", "hourly", "4h", "daily", "business"] | None = None
    at: str | None = Field(default=None, max_length=5)


MaintenanceStepKey = Literal["collect", "clean_up", "check_health", "learn", "suggest", "update", "dream"]


class MaintenanceStepChange(Contract):
    """One step's switch, frequency or bot limit (backend/maintenance.py save_step); only what is sent changes."""

    key: MaintenanceStepKey
    enabled: bool | None = None
    frequency: Literal["run", "day", "week", "custom"] | None = None
    custom_every: int | None = Field(default=None, ge=1, le=999)
    custom_unit: Literal["hours", "days"] | None = None
    max_bots: int | None = Field(default=None, ge=1, le=20)


class MaintenanceUpdate(Contract):
    """The schedule, the pause, the monthly judge spend cap and step changes (backend/maintenance.py save_settings and
    save_step); only what is sent changes."""

    schedule: Literal["hourly", "2h", "3h", "6h", "12h", "daily"] | None = None
    paused: bool | None = None
    monthly_cap_usd: float | None = Field(default=None, ge=0, le=100000)
    steps: list[MaintenanceStepChange] | None = Field(default=None, max_length=8)


class HeartbeatUpdate(Contract):
    """The seconds between Heartbeat beats (backend/heartbeat.py), 5 to 60."""

    interval_s: int = Field(ge=5, le=60)


class MaintenanceRunRequest(Contract):
    """Run now: every step, or the one named (backend/maintenance.py run_now)."""

    step: MaintenanceStepKey | None = None


class SettingsPlan(Contract):
    """Set one settings catalogue entry (backend/settings_catalog.py): the value, and the bot, computer or person it is
    for when the setting is set per one."""

    value: Any = None
    bot: str | None = Field(default=None, max_length=200)
    computer: str | None = Field(default=None, max_length=200)
    person: str | None = Field(default=None, max_length=200)
    id: str | None = Field(default=None, max_length=200)


class SettingsAsk(SettingsPlan):
    """Ask a person who may change a settings catalogue entry to change it (backend/settings_asks.py): the value and
    target as for a plan, `to` a person's id to ask (else an admin, or the owner for the owner's settings), and an
    optional `note` from the asker shown on the request."""

    to: str | None = Field(default=None, max_length=200)
    note: str | None = Field(default=None, max_length=1000)


class LimitRetry(Contract):
    pass


class CompanyPause(Contract):
    """Pause or resume every bot on the team. No fields: the one company pause on record is the whole state."""


class StopTurn(Contract):
    run_id: ID | None = None  # the run the person saw; a newer one is not stopped by mistake
    redirect: ID | None = None  # the caller's queued message the next turn starts with (Stop and redirect)


class AssistantPage(Contract):
    path: Annotated[str, Field(max_length=300)]
    title: Annotated[str, Field(max_length=200)] = ""


class AssistantMessage(Contract):
    text: Annotated[str, Field(min_length=1, max_length=8000)]
    # place "updates" hands the turn the updates the person may read (backend/updates_chat.py).
    place: Literal["updates"] | None = None
    # The old app's Ask panel (ui/app/ask-panel.ts): the page the person is looking at, read only without from_page.
    page: AssistantPage | None = None
    # The page it was written on, {page, label[, item]} (backend/page_owners.py check_from), handed to the turn.
    from_page: dict[str, Any] | None = None


class MakePage(Contract):
    text: Annotated[str, Field(min_length=1, max_length=8000)]


class AssistantUpload(Contract):
    """A message with files in a person's Assistant chat (POST /api/v2/uploads/assistant/messages)."""

    text: Annotated[str, Field(min_length=1, max_length=8000)]
    # Each file's caption, in upload order.
    titles: list[Annotated[StrictStr, Field(max_length=200)]] = Field(default_factory=list, max_length=10)
    page: AssistantPage | None = None  # as AssistantMessage's, sent as JSON
    from_page: dict[str, Any] | None = None  # as AssistantMessage's, sent as JSON


class LibrarianResearch(Contract):
    """A person asks the Librarian to research and add to one page (docs/librarian.md#research)."""

    target: Annotated[str, Field(min_length=1, max_length=300)]  # a doc id, market/<page> or a market entity id
    section: Annotated[str, Field(max_length=300)] = ""  # a heading on it; empty is the whole page
    instructions: Annotated[str, Field(min_length=1, max_length=4000)]


class DocsAsk(Contract):
    question: Annotated[str, Field(min_length=1, max_length=4000)]
    conversation_id: Annotated[str | None, Field(max_length=100)] = None
    new_conversation: bool = False  # close the docs conversation and start a fresh one (no context)


class AssistantConfirm(Contract):
    """A person's Confirm on a card. `drop`: the indexes of a page card's rows they took off (backend/page_chat_cards.py);
    the rest run."""

    drop: list[Annotated[int, Field(ge=0, le=99)]] = Field(default_factory=list, max_length=100)


class AssistantWithdraw(Contract):
    """A bot takes back a Confirm card it proposed; the reason (optional) goes to the person in one line."""

    reason: str = Field(default="", max_length=1000)


class AssistantAction(Contract):
    """What the Assistant proposes: one operation on this API, run as the person only when they
    confirm it (backend/assistant.py)."""

    summary: Annotated[str, Field(min_length=1, max_length=300)]
    method: Literal["POST", "PUT", "PATCH", "DELETE"] = "POST"
    path: Annotated[str, Field(min_length=9, max_length=300)]
    body: dict = Field(default_factory=dict)
    # The Assistant's own background run puts the card in this person's Assistant chat (`for`); otherwise it is the caller's.
    for_person: Annotated[str, Field(min_length=1, max_length=200)] | None = Field(default=None, alias="for")


class AssistantMorning(Contract):
    """The Assistant's one morning message to a person, in their own Assistant chat (backend/assistant.py morning)."""

    for_person: Annotated[str, Field(min_length=1, max_length=200)] = Field(alias="for")
    body: Annotated[str, Field(min_length=1, max_length=2000)]
    # The ids of the tasks, files and pages it names: the same set as the person's last morning is not sent again.
    items: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = Field(default=None, max_length=50)


class InboxOnly(Contract):
    enabled: bool


class ScreenMode(Contract):
    mode: Literal["off", "view", "control"]


class PerformanceMode(Contract):
    mode: Literal["off", "on"]


class BrowserExitPolicy(Contract):
    """A computer's internet shared with bots (backend/browser_exit.py). Omitted bots or cap keep what is stored."""

    sharing: bool
    bots: list[Annotated[str, Field(min_length=1, max_length=128)]] | None = Field(default=None, max_length=500)
    daily_cap_bytes: Annotated[int, Field(strict=True, ge=100_000_000, le=10_000_000_000_000)] | None = None


class BotAppView(Contract):
    """“Can view the app (read only)” for one bot (backend/app_view.py)."""

    on: bool


class BotBrowserExit(Contract):
    """The computer a bot's browser reaches the web through; null is its own."""

    runner_id: Annotated[str, Field(min_length=1, max_length=128)] | None


class BrowserExitTunnel(Contract):
    kind: Literal["browser"] = "browser"
    bot: Annotated[str, Field(min_length=1, max_length=128)]
    host: Annotated[str, Field(min_length=1, max_length=253)]
    port: int


class ModelExitTunnel(Contract):
    kind: Literal["model"]
    attempt_id: ID
    generation: int = Field(ge=1, le=(1 << 63) - 1)


class ModelExitRedemption(Contract):
    tunnel_id: ID
    ticket: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class _Sampled(BaseModel):
    """A newer runner's extra fields are ignored, never refused: samples are diagnostics, not a contract."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


Percent = Annotated[float, Field(ge=0, le=100_000, allow_inf_nan=False)]
Bytes = Annotated[int, Field(ge=0, le=1 << 60)]


class PerformanceDisk(_Sampled):
    volume: str = Field(default="", max_length=40)
    total_bytes: Bytes
    free_bytes: Bytes


class PerformanceProcess(_Sampled):
    """A process name (the executable's, never its arguments) and what every process by that name used."""

    name: str = Field(pattern=r"^[A-Za-z0-9._+-]{1,40}$")
    cpu: Percent = 0
    mem: Bytes = 0
    count: int = Field(default=1, ge=0, le=100_000)


class PerformanceSample(_Sampled):
    interval_s: Literal[30, 60] = 30  # old runners sample twice a minute
    at: float = Field(ge=0, allow_inf_nan=False)
    scope: Literal["host", "container"] = "host"
    # A container's memory is the host's when it has no memory limit; an older runner leaves this out.
    memory_scope: Literal["host", "container"] | None = None
    cpu: float = Field(ge=0, le=100, allow_inf_nan=False)
    cores: int = Field(default=1, ge=1, le=4096)
    load: list[Annotated[float, Field(ge=0, le=100_000, allow_inf_nan=False)]] = Field(
        default_factory=list, max_length=3
    )
    mem_total: Bytes | None = None
    mem_used: Bytes | None = None
    swap_total: Bytes | None = None
    swap_used: Bytes | None = None
    # Raw swap for the simple load reading; macOS omits diagnostic swap because its total grows with use.
    load_swap_total: Bytes | None = None
    load_swap_used: Bytes | None = None
    disk: list[PerformanceDisk] = Field(default_factory=list, max_length=4)
    active: int = Field(default=0, ge=0, le=10_000)
    procs: list[PerformanceProcess] = Field(default_factory=list, max_length=16)


class PerformanceBatch(_Sampled):
    samples: list[PerformanceSample] = Field(min_length=1, max_length=40)


class ScreenSessionStart(Contract):
    control: StrictBool = False


class LoginStart(Contract):
    # Which runtimes the browser can sign in is the manifests' call (backend/model_login.py RUNTIMES).
    runtime: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]*$", max_length=40)]
    profile: Annotated[str, Field(pattern=r"^(?:[a-z0-9]+(?:-[a-z0-9]+)*)?$", max_length=80)] = ""
    # Sign in to another account in place: the old login keeps working until the new one has finished.
    switch: bool = False
    # Switch to subscription, from a page drawn before D11-5: refused with where keys are changed now.
    to: Literal["", "subscription"] = ""


class LogoutStart(Contract):
    runtime: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]*$", max_length=40)]
    profile: Annotated[str, Field(pattern=r"^(?:[a-z0-9]+(?:-[a-z0-9]+)*)?$", max_length=80)] = ""


class RemovalStart(Contract):
    runtime: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]*$", max_length=40)]
    profile: Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=80)]


class SharedKeyUse(Contract):
    """Use the shared key again on a signed-out login. `credential` (attaching a shared key from Add connection) is
    refused: keys are given to computers in Settings > Models now (backend/model_login.py MOVED)."""

    runtime: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]*$", max_length=40)]
    credential: str = Field(default="", max_length=100)


class LoginCode(Contract):
    code: Annotated[str, Field(min_length=1, max_length=2000)]  # a Google sign-in's whole callback address


class LoginPhase(Contract):
    phase: str = Field(max_length=60)
    elapsed_ms: int = Field(default=0, ge=0)
    exit_code: int | None = None


class LoginTrace(Contract):
    """Why a Connect failed, as its computer saw it (runner-rs/src/login.rs `Diag`); model_login.clean_trace scrubs it
    again before anything is kept."""

    category: str = Field(default="", max_length=60)
    phases: list[LoginPhase] = Field(default_factory=list, max_length=80)
    screen: str = Field(default="", max_length=4000)


class LoginReport(Contract):
    state: Literal["starting", "waiting", "finishing", "signed_in", "signed_out", "done", "failed"]
    url: str = Field(default="", max_length=2100)
    code: str = Field(default="", max_length=40)
    lines: list[str] = Field(default_factory=list, max_length=40)
    message: str = Field(default="", max_length=500)
    code_taken: bool = False
    trace: LoginTrace | None = None


class HarnessAction(Contract):
    harness: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$", max_length=60)]
    action: Literal["update", "pin", "unpin"]


class HarnessChoice(Contract):
    harness: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$", max_length=60)]
    enabled: StrictBool


class HarnessActionReport(Contract):
    state: Literal["running", "done", "failed"]
    message: str = Field(default="", max_length=500)


class UpdateKpi(Contract):
    name: Annotated[str, Field(min_length=1, max_length=80)]
    value: Annotated[str, Field(min_length=1, max_length=40)] | float
    unit: Annotated[str, Field(max_length=20)] | None = None
    series: list[float] | None = Field(default=None, max_length=60)
    note: Annotated[str, Field(max_length=300)] | None = None


class UpdateSlides(Contract):
    """A week in review's slides; the word limits are the linter's, so a long one is refused with how to fix it."""

    goal: Annotated[str, Field(max_length=1000)] = ""
    kpis: list[UpdateKpi] = Field(default_factory=list, max_length=20)
    done: list[Annotated[str, Field(max_length=1000)]] = Field(default_factory=list, max_length=20)
    focus: list[Annotated[str, Field(max_length=1000)]] = Field(default_factory=list, max_length=20)
    blockers: list[Annotated[str, Field(max_length=1000)]] = Field(default_factory=list, max_length=20)


class UpdatePost(Contract):
    body: Annotated[str, Field(max_length=20_000)] = ""  # a daily's bullets
    headline: Annotated[str, Field(max_length=300)] | None = None  # ignored: an update is its bullets
    kind: Literal["daily", "weekly"] | None = None
    slides: UpdateSlides | None = None  # a week in review
    day: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")] | None = None  # only a day Tico asked to redo
    skip: bool = False  # nothing real to report: nothing is posted, and the request finishes skipped
    replace_draft: bool = False  # a person's own words over their Assistant draft
    # What a bot's turn reports back (a learning or suggestion delivery): how many learnings it kept (at most 15),
    # the suggestions it acted on, and the delivery this post answers.
    learnings_saved: Annotated[int, Field(ge=0, le=15)] | None = None
    suggestions_seen: list[Annotated[str, Field(max_length=300)]] | None = Field(default=None, max_length=10)
    delivery_batch_id: Annotated[str, Field(max_length=80)] | None = None


class UpdateRedo(Contract):
    kind: Literal["daily", "weekly"] = "weekly"
    day: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
    bots: list[Annotated[str, Field(max_length=80)]] | None = Field(default=None, max_length=200)
    managers: bool = False  # also the bots above `bots`


class UpdateRead(Contract):
    ids: list[ID] = Field(default_factory=list, max_length=500)
    all: bool = False
    read: bool = True


class UpdateArchive(Contract):
    ids: list[ID] = Field(min_length=1, max_length=500)
    archived: bool = True


class UpdateReply(Contract):
    text: Text


class UpdateSettings(Contract):
    daily: bool | None = None
    weekly: bool | None = None
    every_days: StrictInt | None = Field(default=None, ge=1, le=30)


class PersonalTokenCreate(Contract):
    """A personal API token (backend/personal_tokens.py): a label to tell it apart in the list
    and how long it lives; 90 days unless asked, never more than a year."""

    label: str = Field(min_length=1, max_length=80)
    expires_in_days: int = Field(default=90, ge=1, le=365)


class SetupHandoff(Contract):
    """The one-time secret of the setup handoff (backend/setup_handoff.py). It is checked against the pattern a secret
    has in the handler, so a wrong one is refused like a spent one, and no validation message repeats it."""

    secret: str = Field(default="", max_length=512, repr=False)


class ServiceKeyCreate(Contract):
    """A service key (backend/service_keys.py): the label names the system that holds it, on every
    task it files. `tasks` files tasks; `update` checks for, starts and follows an update of this install."""

    label: str = Field(min_length=1, max_length=80)
    scope: Literal["tasks", "update"] = "tasks"


class InboundTask(Contract):
    """What one piece of another system's work should look like now (POST /api/v2/inbound/tasks).
    `owner`, `title` and `body` are needed only when the call files the task; anything left out
    stays as it is."""

    key: str = Field(min_length=1, max_length=200)  # the other system's own id for the work
    owner: ID | None = None  # human:<id>, bot:<slug> or a person's email
    title: str | None = Field(default=None, min_length=1, max_length=300)
    body: Text | None = None
    labels: list[str] | None = Field(default=None, max_length=20)
    links: list[str] = Field(default_factory=list, max_length=20)
    due: str | None = None
    close: bool = False
    note: str | None = Field(default=None, max_length=200_000)


class RuleCreate(Contract):
    """A wake rule (backend/rules.py): in this scope, when this event happens (and `when` holds), do `then`."""

    scope_kind: Literal["team", "pipeline", "department", "bot", "task"]
    scope_id: str = Field(default="", max_length=120)
    event: str = Field(min_length=1, max_length=60)
    then: Literal["ignore", "note", "batch", "wake", "ask", "action"]
    when: dict | None = None
    params: dict | None = None
    on: bool | None = None
    position: int | None = Field(default=None, ge=0, le=100_000)
    note: str | None = Field(default=None, max_length=500)


class RuleUpdate(Contract):
    expected_revision: int = Field(ge=1)
    event: str | None = Field(default=None, min_length=1, max_length=60)
    then: Literal["ignore", "note", "batch", "wake", "ask", "action"] | None = None
    when: dict | None = None
    params: dict | None = None
    on: bool | None = None
    position: int | None = Field(default=None, ge=0, le=100_000)
    note: str | None = Field(default=None, max_length=500)


class RuleDelete(Contract):
    expected_revision: int | None = Field(default=None, ge=1)


class RuleSuggestionAct(Contract):
    pass


# ----------------------------------------------------------------------------- brand, growth
# The brand page (backend/brand.py): one body per version, each section optional. The draft is written a
# section at a time (null removes one) and checked whole against these shapes.
S80 = Annotated[str, Field(max_length=80)]
S300 = Annotated[str, Field(max_length=300)]
S1000 = Annotated[str, Field(max_length=1000)]


class BrandVoice(Contract):
    trait: S80
    do: S300 = ""
    dont: S300 = ""


class BrandTone(Contract):
    situation: S80
    guide: S300 = ""


class BrandWordUse(Contract):
    word: S80
    not_: S300 = Field(default="", alias="not")
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True, serialize_by_alias=True)


class BrandWordAvoid(Contract):
    word: S80
    why: S300 = ""
    level: Literal["warn", "block"] = "warn"


class BrandWords(Contract):
    use: list[BrandWordUse] = Field(default_factory=list, max_length=100)
    avoid: list[BrandWordAvoid] = Field(default_factory=list, max_length=200)


class BrandNaming(Contract):
    name: S80
    rule: S300 = ""
    wrong: list[S80] = Field(default_factory=list, max_length=20)


class BrandColor(Contract):
    name: S80
    hex: Annotated[str, Field(pattern=r"^#[0-9A-Fa-f]{3,8}$")]


class BrandVisual(Contract):
    colors: list[BrandColor] = Field(default_factory=list, max_length=30)
    fonts: list[S80] = Field(default_factory=list, max_length=10)
    logo_files: list[S300] = Field(default_factory=list, max_length=20)
    imagery: S1000 = ""


class BrandClaim(Contract):
    claim: S300
    proof: S1000 = ""
    check: S300 = ""
    status: Literal["proven", "due"] = "proven"


class BrandClaims(Contract):
    allowed: list[BrandClaim] = Field(default_factory=list, max_length=100)
    never: list[S300] = Field(default_factory=list, max_length=100)


class BrandExample(Contract):
    text: S1000
    verdict: Literal["on", "off"]
    why: S300 = ""


class BrandBody(Contract):
    name: Annotated[str, Field(max_length=60)] | None = None
    positioning: Annotated[str, Field(max_length=120)] | None = None
    voice: list[BrandVoice] | None = Field(default=None, max_length=12)
    tone: list[BrandTone] | None = Field(default=None, max_length=20)
    words: BrandWords | None = None
    naming: list[BrandNaming] | None = Field(default=None, max_length=50)
    visual: BrandVisual | None = None
    claims: BrandClaims | None = None
    examples: list[BrandExample] | None = Field(default=None, max_length=30)


class PageDraft(Contract):
    """`sections`: {name: value or null}; null removes the section. `revision` is the draft's as read; leave it out to
    write without the check."""

    sections: dict[str, Any] = Field(default_factory=dict)
    revision: int | None = None


class PagePublish(Contract):
    note: str = Field(default="", max_length=500)


class PageCheck(Contract):
    text: str = Field(max_length=200_000)


# Growth (backend/modules/growth/growth.py)
class GrowthChannelCreate(Contract):
    slug: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")]
    name: Annotated[str, Field(min_length=1, max_length=80)]
    track: Literal["performance", "brand"] = "performance"
    stage: Literal["idea", "testing", "scaling", "paused"] = "idea"
    owner_ref: str | None = Field(default=None, max_length=200)
    budget_month: float | None = Field(default=None, ge=0)
    source_id: str | None = Field(default=None, max_length=200)
    why: str = Field(default="", max_length=1000)
    guardrail_kpi_id: str | None = Field(default=None, max_length=200)
    guardrail_max: float | None = None
    input_kpi_id: str | None = Field(default=None, max_length=200)
    sort: int = 0
    segment: str | None = Field(default=None, max_length=80)  # a segment's slug or name; blank is company-wide


class GrowthChannelUpdate(Contract):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    track: Literal["performance", "brand"] | None = None
    stage: Literal["idea", "testing", "scaling", "paused"] | None = None
    owner_ref: str | None = Field(default=None, max_length=200)
    budget_month: float | None = Field(default=None, ge=0)
    source_id: str | None = Field(default=None, max_length=200)
    why: str | None = Field(default=None, max_length=1000)
    guardrail_kpi_id: str | None = Field(default=None, max_length=200)
    guardrail_max: float | None = None
    input_kpi_id: str | None = Field(default=None, max_length=200)
    sort: int | None = None
    segment: str | None = Field(default=None, max_length=80)  # a segment's slug or name; "" or null is company-wide


# A segment (backend/modules/growth/growth_segments.py): who the team sells to. Blank money and minimum fall back to the settings.
class GrowthSegmentCreate(Contract):
    slug: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")]
    name: Annotated[str, Field(min_length=1, max_length=80)]
    customer_rule: str = Field(default="", max_length=1000)
    churn_days: int = Field(default=0, ge=0, le=730)
    revenue_month: float | None = Field(default=None, ge=0)
    margin_pct: float | None = Field(default=None, ge=0, le=100)
    min_cohort: int | None = Field(default=None, ge=5, le=100000)
    sort: int = 0
    owner_ref: str | None = Field(default=None, max_length=200)
    value_kind: Literal["revenue", "retention"] = "revenue"


class GrowthSegmentUpdate(Contract):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    customer_rule: str | None = Field(default=None, max_length=1000)
    churn_days: int | None = Field(default=None, ge=0, le=730)
    revenue_month: float | None = Field(default=None, ge=0)
    margin_pct: float | None = Field(default=None, ge=0, le=100)
    min_cohort: int | None = Field(default=None, ge=5, le=100000)
    sort: int | None = None
    owner_ref: str | None = Field(default=None, max_length=200)
    value_kind: Literal["revenue", "retention"] | None = None


class GrowthLineUse(Contract):
    use: Literal["trace", "source"]


# A synced source's kind (backend/modules/growth/growth_sync.py): file import, database query, Finance ad spend
# (backend/modules/growth/growth_finance.py) and bot cost.
GrowthSyncKind = Literal["file", "db_query", "finance_ad_spend", "bot_cost"]


class GrowthSyncMap(Contract):
    # "customers": each run posts customer rows (backend/modules/growth/growth_customers.py) and maps no numbers.
    shape: Literal["numbers", "customers"] | None = None
    month: str | None = Field(default=None, min_length=1, max_length=80)
    channel: str | None = Field(default=None, min_length=1, max_length=80)
    fields: dict[Annotated[str, Field(max_length=40)], Annotated[str, Field(max_length=80)]] | None = None
    # A database query source: the database (as `tico db` names it), a named query in its catalog, and the bot granted
    # that database, which runs it daily.
    database: str | None = Field(default=None, min_length=1, max_length=80)
    query: str | None = Field(default=None, min_length=1, max_length=120)
    bot: str | None = Field(default=None, min_length=1, max_length=200)
    # Finance ad spend: campaign key (platform:account:campaign) -> channel slug; "unknown" or "" is Unknown.
    campaigns: dict[Annotated[str, Field(max_length=200)], Annotated[str, Field(max_length=80)]] | None = Field(
        default=None, max_length=2000
    )


class GrowthSourceCreate(Contract):
    truth_for: Annotated[str, Field(min_length=1, max_length=80)]
    system: Annotated[str, Field(min_length=1, max_length=80)]
    reach_kind: Literal["mcp", "credential", "url", "person"] | None = None  # a file source defaults to person
    reach_ref: str = Field(default="", max_length=300)
    may: str = Field(default="", max_length=300)
    owner_ref: str | None = Field(default=None, max_length=200)
    sync_kind: GrowthSyncKind | None = None
    sync_map: GrowthSyncMap | None = None
    refresh_hours: int | None = Field(default=None, ge=1, le=24 * 92)


class GrowthProposal(Contract):
    """A bot's channel, source or both, that it will own, for the owner or an admin to OK (backend/modules/growth/growth_proposals.py)."""

    channel: GrowthChannelCreate | None = None
    source: GrowthSourceCreate | None = None
    for_channel: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    ask: str | None = Field(default=None, max_length=200)


class GrowthSourceUpdate(Contract):
    truth_for: str | None = Field(default=None, min_length=1, max_length=80)
    system: str | None = Field(default=None, min_length=1, max_length=80)
    reach_kind: Literal["mcp", "credential", "url", "person"] | None = None
    reach_ref: str | None = Field(default=None, max_length=300)
    may: str | None = Field(default=None, max_length=300)
    owner_ref: str | None = Field(default=None, max_length=200)
    sync_kind: GrowthSyncKind | None = None  # null stops syncing: its numbers become typeable again
    sync_map: GrowthSyncMap | None = None
    refresh_hours: int | None = Field(default=None, ge=1, le=24 * 92)


class GrowthSourceRows(Contract):
    """One run's input: a CSV, or rows (each a column-to-value object), or the error the fetch ended with."""

    csv: str | None = Field(default=None, max_length=1_000_000)
    rows: list[dict[Annotated[str, Field(max_length=80)], str | float | int | None]] | None = Field(
        default=None, max_length=5000
    )
    error: str | None = Field(default=None, max_length=2000)


class GrowthConflictResolve(Contract):
    channel: str | None = Field(default=None, max_length=40)  # a channel slug; "unknown" or null is Unknown
    month: Annotated[str, Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")]
    field: Literal[
        "spend", "bot_cost", "new_customers", "kept_d30", "kept_d90", "kept_d180", "revenue_month", "margin_pct"
    ]
    keep: Literal["typed", "source", "computed"]
    # What the typed number differs from: a synced source's value (the default) or the figure computed from customers.
    against: Literal["source", "computed"] | None = None


class GrowthCohortSet(Contract):
    channel: str | None = Field(default=None, max_length=40)  # a channel slug; "unknown" or null is Unknown
    month: Annotated[str, Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")]
    spend: float | None = Field(default=None, ge=0)
    bot_cost: float | None = Field(default=None, ge=0)
    new_customers: int | None = Field(default=None, ge=0)
    kept_d30: float | None = Field(default=None, ge=0, le=100)
    kept_d90: float | None = Field(default=None, ge=0, le=100)
    kept_d180: float | None = Field(default=None, ge=0, le=100)
    revenue_month: float | None = Field(default=None, ge=0)
    margin_pct: float | None = Field(default=None, ge=0, le=100)
    quality: Literal["actual", "estimate"] | None = None
    sources: dict[Annotated[str, Field(max_length=40)], Annotated[str, Field(max_length=300)]] | None = None


class GrowthSettingsUpdate(Contract):
    unit: str | None = Field(default=None, min_length=1, max_length=40)
    revenue_month: float | None = Field(default=None, ge=0)
    margin_pct: float | None = Field(default=None, ge=0, le=100)
    min_cohort: int | None = Field(default=None, ge=5, le=100000)  # the fewest customers a cohort needs for a rate
    time_zone: str | None = Field(default=None, min_length=1, max_length=64)  # IANA; customer dates are read in it
    key_readers: list[Annotated[str, Field(max_length=200)]] | None = Field(default=None, max_length=50)


# Customer facts (backend/modules/growth/growth_customers.py): CSV text, or rows as objects. The cells are checked by the load itself,
# whose refusals never echo a value; nothing here constrains a cell, so the contract's 422 has none to echo either.
class GrowthCustomersLoad(Contract):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False, defer_build=True)
    csv: str | None = Field(default=None, max_length=20_000_000)
    rows: list[dict[str, str | float | int | None]] | None = Field(default=None, max_length=200_000)

    @model_validator(mode="after")
    def one_shape(self):
        if (self.csv is None) == (self.rows is None):
            raise ValueError("send csv or rows, not both")
        return self


# Growth core pushes (backend/modules/growth/growth_core.py): cohort rows or costs of one source, as CSV text or rows as objects. The
# cells are checked by the push itself, so a refusal names the column and row, never a value.
class GrowthCorePush(Contract):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False, defer_build=True)
    source: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9:_.-]{0,79}$")]
    csv: str | None = Field(default=None, max_length=5_000_000)
    rows: list[dict[str, str | float | int | None]] | None = Field(default=None, max_length=20_000)

    @model_validator(mode="after")
    def one_shape(self):
        if (self.csv is None) == (self.rows is None):
            raise ValueError("send csv or rows, not both")
        return self


# Tools (backend/modules/channels/mail/mailboxes.py): connect a mailbox, and who can use it.
MailboxLevel = Literal["read", "read_write"]


class MailboxCreate(Contract):
    address: Annotated[str, Field(min_length=3, max_length=254)]
    shared: StrictBool = False


class MailboxAccessCreate(Contract):
    grantee_type: Literal["person", "bot"]
    grantee_id: ID
    level: MailboxLevel


class MailboxAccessUpdate(Contract):
    level: MailboxLevel


class MailboxContactsUpdate(Contract):
    on: StrictBool
