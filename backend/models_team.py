"""Requests about the team (backend/models.py re-exports each): bots, their owners, access, skills, groups, seats,
routines and settings, and people's access, limits and key grants."""

# pyright: strict

from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    AliasChoices,
    ConfigDict,
    Field,
    StrictBool,
    model_validator,
)

from .models_base import (
    ID,
    Slug,
    repo_reference,
    Repo,
    Contract,
)

from .models_tasks import CompactAt, OutputStyle, Verbosity


class BotOwners(Contract):
    owners: list[ID] = Field(min_length=1, max_length=50)
    expected_revision: int = Field(ge=1)


class AccessAudience(Contract):
    """One level of a bot's access: everyone, or these people, teams and bots."""

    everyone: bool = False
    people: list[ID] = Field(default_factory=list, max_length=500)
    teams: list[ID] = Field(default_factory=list, max_length=500)
    bots: list[Slug] = Field(default_factory=list, max_length=500)


class BotAccess(Contract):
    see: AccessAudience
    read: AccessAudience
    write: AccessAudience
    revision: int = Field(ge=1)
    # Agent Ops making the change the requester asked for in chat ("turn", or their message's id).
    on_behalf_of: ID | None = None


class TeammateAccess(Contract):
    """A person's or a group's See, Read and Write (backend/teammate_access.py), in a bot's shape. `revision` is the
    one the editor read: 0 while they still have the defaults."""

    see: AccessAudience
    read: AccessAudience
    write: AccessAudience
    revision: int = Field(ge=0)
    on_behalf_of: ID | None = None


# A bot's instructions (its AGENTS.md) as a person reviewed them, one limit wherever they are sent: registering a bot,
# adding one from the catalog and the first-run wizard. The longest shipped template is about half of it, and
# backend/tests/test_onboarding.py checks every one against it.
INSTRUCTIONS_MAX = 50_000


class BotRegister(Contract):
    """Register a bot with the server, planned, before Agent Ops builds its repository. Left out, the slug is
    picked from the name (or the template's name)."""

    slug: Slug | None = None
    display_name: str = Field(default="", max_length=100)
    description: str = Field(default="", max_length=2000)
    reports_to: ID | None = None
    template: str = Field(default="", max_length=80)
    instructions: str = Field(default="", max_length=INSTRUCTIONS_MAX)
    title_prefix: str = Field(default="", max_length=100)
    model: ID | None = None
    build: bool = False
    on_behalf_of: ID | None = None


class CopiedTool(Contract):
    """What the original's `tools:` names about a credential it needs: the variable's name, never a value."""

    service: str = Field(default="", max_length=100)
    env: str = Field(pattern=r"^[A-Z_][A-Z0-9_]*$", max_length=100)


class BotCopy(Contract):
    """Copy a bot into a new, independent one the requester owns (backend/bot_copy.py). `sha` and `tools` are what the computer
    that holds the original's repository read from it; the new repository is made on that computer."""

    slug: Slug | None = None
    display_name: str = Field(default="", max_length=100)
    with_memory: bool = False
    computer: str = Field(default="", max_length=200)
    sha: str = Field(default="", pattern=r"^([0-9a-f]{40})?$")
    tools: list[CopiedTool] = Field(default_factory=list, max_length=50)


class BotUpdateFromOriginal(Contract):
    """Without `applied_sha`: what a copy was copied from. With it: the original's commit the copy is now up to date with."""

    applied_sha: str = Field(default="", pattern=r"^([0-9a-f]{40})?$")


class SuggestedFile(Contract):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)  # a file's own whitespace is its content
    path: str = Field(min_length=1, max_length=300)
    content: str | None = Field(default=None, max_length=200_000)  # None: the copy deleted it


class BotSuggest(Contract):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    files: list[SuggestedFile] = Field(min_length=1, max_length=50)
    diff: str = Field(default="", max_length=100_000)
    held_back: list[str] = Field(default_factory=list, max_length=100)
    title: str = Field(default="", max_length=200)


class SkillCopy(Contract):
    skill: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,79}$")
    to: list[Slug] = Field(min_length=1, max_length=20)


class SkillFile(Contract):
    """One text file of a skill folder. Its path and size are checked by the rules in clients/skills.py, not here."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)  # a file's own whitespace is its content
    path: str
    content: str


class SkillSource(Contract):
    """Where a proposal came from, as the proposer names it; the server says who proposed it (backend/skills.py)."""

    repo_path: str | None = Field(default=None, max_length=300)
    url: str | None = Field(default=None, max_length=500)


class SkillPropose(Contract):
    name: str
    files: list[SkillFile]
    source: SkillSource | None = None
    note: str = Field(default="", max_length=200)
    base_version: int | None = Field(default=None, ge=1)
    task_id: str | None = Field(default=None, max_length=200)


class SkillApprove(Contract):
    acknowledged: bool = False


class SkillDecline(Contract):
    reason: str = Field(min_length=1, max_length=300)


class SkillInstall(Contract):
    target_type: Literal["Bot", "Human"]
    target_id: ID
    version_policy: Literal["latest", "pinned"] = "latest"
    pinned_version: int | None = Field(default=None, ge=1)


class SkillTarget(Contract):
    target_type: Literal["Bot", "Human"]
    target_id: ID


class SkillInstallBulk(Contract):
    targets: list[SkillTarget] = Field(min_length=1, max_length=200)
    version_policy: Literal["latest", "pinned"] = "latest"
    pinned_version: int | None = Field(default=None, ge=1)


class BotCoOwners(Contract):
    """Add or remove people who own a bot (its creator is the first)."""

    add: list[ID] = Field(default_factory=list, max_length=50)
    remove: list[ID] = Field(default_factory=list, max_length=50)
    on_behalf_of: ID | None = None

    @model_validator(mode="after")
    def has_change(self):
        if not (self.add or self.remove):
            raise ValueError("Name someone to add or remove")
        return self


class GroupMembers(Contract):
    """Teammates of a group: humans by id, bots by slug."""

    people: list[ID] = Field(default_factory=list, max_length=200)
    bots: list[ID] = Field(default_factory=list, max_length=200)


class GroupCreate(Contract):
    """A new group: a name, where it nests (a group id; none = top level) and who is in it from the start."""

    name: str = Field(min_length=1, max_length=60)
    parent: ID | None = None
    add: GroupMembers = Field(default_factory=GroupMembers)
    bet_id: ID | None = None  # the strategy bet the group serves (owner only)
    lead: str | None = Field(default=None, max_length=200)  # `bot:<slug>` or `person:<id>`, a teammate of the group


class GroupUpdate(Contract):
    """Rename a group, move it under another (`parent`; "" = top level), and add or remove teammates. A teammate
    added to a group leaves the one it was in."""

    name: str | None = Field(default=None, min_length=1, max_length=60)
    parent: str | None = Field(default=None, max_length=200)
    add: GroupMembers = Field(default_factory=GroupMembers)
    remove: GroupMembers = Field(default_factory=GroupMembers)
    bet_id: str | None = Field(default=None, max_length=200)  # "" unlinks it from its bet (owner only)
    lead: str | None = Field(default=None, max_length=200)  # `bot:<slug>` or `person:<id>`; "" = no lead


class ReportOrder(Contract):
    """A manager's direct reports in the order the team chart shows them: bot slugs and human ids (`bot:` or `human:`
    in front when one could be either). Reports left out keep their places."""

    reports: list[ID] = Field(min_length=1, max_length=200)


class BotDefinitionCreate(Contract):
    private_tasks_default: StrictBool = False
    slug: Slug | None = None  # left out, picked from the display name
    display_name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=2000)
    reports_to: ID | None = None
    status: Literal["active", "paused", "planned"] = "planned"
    repo: Repo = ""
    thread_mode: Literal["personal", "shared"] = "personal"
    shared: bool = False
    model: str = Field(default="", max_length=200)
    effort: str = Field(default="", max_length=200)
    harness: ID | None = None
    # Where its conversation compacts; left out, it follows its model's default (backend/providers.py compact_default).
    compact_at: CompactAt | None = None
    operator: ID | None = None
    # Who the bot works for (shared-room members). Left out, that is its operator; who may use it is
    # its access (docs/permissions.md), which starts Open.
    owners: list[ID] = Field(default_factory=list, max_length=50)
    runner_id: ID | None = None
    # "Add from catalog": the template this bot is built from and the instructions a person
    # reviewed for it. Both are empty for a bot typed in by hand.
    template: str = Field(default="", max_length=80)
    instructions: str = Field(default="", max_length=INSTRUCTIONS_MAX)
    # A bot moving here from another server (its address or name): its repository, made there long before this bot,
    # is this company's own from the start, whatever its name (backend/repositories.py, Homes).
    moved_from: str = Field(default="", max_length=200)


class BotBranch(Contract):
    runner_id: ID | None = None


class OnboardingComplete(Contract):
    """Mark onboarding complete (a person above the bot), or the bot's own "I'm ready" with what it learned."""

    summary: Annotated[str, Field(max_length=2000)] = ""


class SeatCreate(Contract):
    """A Recruiting seat: a role on the org chart with its job description and reporting line, and no bot."""

    title: Annotated[str, Field(min_length=1, max_length=120)]
    description: Annotated[str, Field(max_length=8000)] = ""
    reports_to: Annotated[str, Field(max_length=200)] = (
        ""  # `human:<id>`, a bot's slug or `seat:<id>`; the caller by default
    )
    team: Annotated[str, Field(max_length=100)] = ""


class SeatBatchCreate(Contract):
    """A single confirmed group of Recruiting seats."""

    seats: Annotated[list[SeatCreate], Field(min_length=1, max_length=50)]


class SeatUpdate(Contract):
    title: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    description: Annotated[str, Field(max_length=8000)] | None = None
    reports_to: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    team: Annotated[str, Field(max_length=100)] | None = None


class SeatDraft(Contract):
    """A job description for a seat not posted yet, drafted from its title (backend/recruiting.py `draft`)."""

    title: Annotated[str, Field(min_length=1, max_length=120)]
    reports_to: Annotated[str, Field(max_length=200)] = ""
    team: Annotated[str, Field(max_length=100)] = ""
    redraft: bool = False  # one model rewrite, when the server has a key


class SeatHire(Contract):
    """The candidate picked for a seat: a Tico template, on its suggested model unless `model` names another, named
    after the seat unless `name` says otherwise, and on `runner_id`'s computer when one is chosen."""

    template: Annotated[str, Field(min_length=1, max_length=80)]
    model: Annotated[str, Field(max_length=200)] = ""
    name: Annotated[str, Field(max_length=100)] = ""
    runner_id: ID | None = None
    # With `model`: the harness and effort picked with it, and where its conversation compacts (left out, the model's default).
    harness: ID | None = None
    effort: Annotated[str, Field(max_length=200)] = ""
    compact_at: CompactAt | None = None


class BotArchive(Contract):
    successor: ID | None = None  # a bot that takes its open tasks and any team it roots
    expected_revision: int = Field(ge=1)
    # A Hermes bot's agent keeps its credential after the bot is archived and keeps reporting in to a bot that
    # no longer answers; revoking it with the archive is the default (backend/agents.py).
    revoke_agent: bool = True
    # Agent Ops applying a person's own request, as for a definition change (backend/app.py).
    on_behalf_of: ID | None = None


class BotDefinitionUpdate(Contract):
    private_tasks_default: StrictBool | None = None
    # A new slug: the label people type (@slug) and read. The bot's id, its history and every reference keep as they are.
    slug: Slug | None = None
    template: str | None = Field(default=None, max_length=80)
    display_name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=2000)
    reports_to: ID | None = None
    bot_contact: Literal["open", "replies", "tasks"] | None = None
    status: Literal["active", "paused", "planned"] | None = None
    repo: Annotated[str, Field(min_length=1, max_length=200), AfterValidator(repo_reference)] | None = None
    thread_mode: Literal["personal", "shared"] | None = None
    # Temporary work expected to end: a flag, not "Project"/"Temp" in the name.
    temp: bool | None = None
    shared: bool | None = None
    session: Literal["bot", "task"] | None = None
    # Unset or `parent`: a subtask continues its parent task's session (hubdb.session_root); `own`: its own session.
    subtask_session: Literal["parent", "own"] | None = None
    # `on`: each task the bot owns is worked as a goal (execution.task_goal); unset or `off`: not.
    task_goal: Literal["on", "off"] | None = None
    # `check`: a subtask it is handed under another's task runs on the company's check model
    # (check_models.review_default); unset or `own`: its own model.
    review_model: Literal["check", "own"] | None = None
    # `on`: each run's raw provider stream is kept a week for replay fixtures (backend/stream_capture.py); owner only.
    capture_stream: Literal["on", "off"] | None = None
    # Subscribe to updates: which feeds it hears about as quiet notes (backend/update_feeds.py); empty is none.
    update_subscriptions: list[Literal["templates", "tico"]] | None = Field(default=None, max_length=2)
    expected_revision: int = Field(ge=1)
    # Agent Ops applying a person's own request: the id of that person's message to Agent Ops. The
    # change is checked as that person, never as Agent Ops (backend/bot_status_routes.py update_bot).
    on_behalf_of: ID | None = None

    @model_validator(mode="after")
    def has_change(self):
        if not (self.model_fields_set - {"expected_revision", "on_behalf_of"}):
            raise ValueError("Provide at least one bot definition field to change")
        return self


class BotGoals(Contract):
    goals: str = Field(default="", max_length=8000)


RoutineKey = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")]


class RoutineCreate(Contract):
    """A routine: what a bot is told, and when (backend/routines.py). `cron` (five fields, in
    `timezone`) or `on` (an event the hub emits), never both. `key` names the routine stably so
    creating it again updates it instead of adding a twin."""

    title: str = Field(min_length=1, max_length=300)
    text: str = Field(default="", max_length=100_000)
    cron: str = Field(default="", max_length=100)
    on: str = Field(default="", max_length=100)
    timezone: str = Field(default="", max_length=100)
    enabled: bool = True
    key: RoutineKey | None = None


class RoutineUpdate(Contract):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    text: str | None = Field(default=None, max_length=100_000)
    cron: str | None = Field(default=None, max_length=100)
    on: str | None = Field(default=None, max_length=100)
    timezone: str | None = Field(default=None, max_length=100)
    enabled: bool | None = None


class PersonUpdate(Contract):
    # The line under their name and the description under that.
    title: str | None = Field(default=None, max_length=120)
    about: str | None = Field(default=None, max_length=2000)
    goals: str | None = Field(default=None, max_length=8000)
    notes: str | None = Field(default=None, max_length=20_000)
    # Their GitHub login ("" clears it): a review request naming it puts them on the linked task.
    github: str | None = Field(default=None, pattern=r"^@?[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})?$|^$")
    notify_slack_bot_messages: bool | None = None
    # Whether the Assistant drafts their daily update (on unless turned off).
    update_draft: bool | None = None
    # Browser notifications for Needs you while the page is in the background (off unless turned on).
    notify_browser: bool | None = None
    # Email digests of the threads they follow on digest (off unless turned on by the person; on by default).
    email_digest: bool | None = None
    # Bots whose messages to this person stay in Tico even while bot messages in Slack are on.
    slack_muted_bots: list[Slug] | None = Field(default=None, max_length=200)
    # Where this person sits on the org chart: another person's id, or "" for the top.
    reports_to: str | None = Field(default=None, max_length=80)
    # Someone who no longer works here is removed from the org chart. The
    # owner takes someone off the org chart; their history stays, they drop out of every list.
    left: bool | None = None
    # Agent Ops making the change a person asked for in chat, as that person (app.delegated_identity).
    on_behalf_of: ID | None = None

    @model_validator(mode="after")
    def has_change(self):
        if not (self.model_fields_set - {"on_behalf_of"}):
            raise ValueError(
                "Provide title, about, goals, notes, notify_slack_bot_messages, update_draft, notify_browser, email_digest, slack_muted_bots, github, reports_to or left"
            )
        return self


class BotPlacement(Contract):
    runner_id: ID
    expected_generation: int = Field(ge=0)
    expected_revision: int = Field(ge=1)
    on_behalf_of: ID | None = None


class BotModel(Contract):
    model: ID
    effort: ID | None = None
    harness: ID | None = None
    expected_revision: int = Field(ge=1)


class BotFallbackChoice(Contract):
    harness: ID
    model: ID
    effort: ID | None = None
    # Where it compacts while on the fallback; none is "Same as bot", lowered to fit its model (providers.with_compact_default).
    compact_at: CompactAt | None = None


class BotFallback(Contract):
    fallback: BotFallbackChoice | None = None
    expected_revision: int = Field(ge=1)


class BotTurnsAtOnce(Contract):
    # Required, as for a computer: omission is refused; null is no limit.
    turns_at_once: int | None = Field(
        ...,
        ge=1,
        le=256,
        strict=True,
        description="Most turns this bot runs at once across all computers. Null is no limit.",
    )
    expected_revision: int


class BotManagesReports(Contract):
    """Whether this bot changes its direct reports' model, task model, name and description (backend/report_managers.py).
    A person who manages the bot sets it; the team rule `managers_manage_reports` is the owner's."""

    manages_reports: StrictBool
    expected_revision: int = Field(ge=1)


class BotTaskChoice(Contract):
    """What a bot's tasks run on. Each part is optional on its own: no model is the bot's own model, so this can set
    only the task effort or only the task context length (backend/task_models.py)."""

    harness: ID | None = None
    model: ID | None = None
    effort: ID | None = None
    compact_at: CompactAt | None = None


class BotTaskModel(Contract):
    task_model: BotTaskChoice | None = Field(
        None,
        description="Harness, model, effort and context length for the "
        "bot's tasks; a missing model is the bot's own, and null clears all of it",
    )
    expected_revision: int = Field(ge=1)


class BotCompactAt(Contract):
    # Required: null clears the saved size, and the bot follows its model's default again (providers.compact_default).
    compact_at: CompactAt | None = Field(
        description="Where the bot's conversation compacts, in tokens; null puts it back on its model's default"
    )
    expected_revision: int = Field(ge=1)


class BotOutputStyle(Contract):
    # Required: null or "Default" clears it, back to Claude Code's own. Kept on any harness; only a Claude Code turn
    # uses it (backend/harnesses.py output_style).
    output_style: OutputStyle | None = Field(
        description="Claude Code's output style for the bot's turns; null or Default is Claude Code's own"
    )
    expected_revision: int = Field(ge=1)


class BotVerbosity(Contract):
    # Required: null clears it, back to the model's own. Kept on any harness; only a Codex turn uses it.
    verbosity: Verbosity | None = Field(
        description="Codex's model_verbosity for the bot's turns; null is the model's own"
    )
    expected_revision: int = Field(ge=1)


class BotTaskCondition(Contract):
    """One row of a filter tab (backend/bot_task_tabs.py FIELDS): a task must match every row. A list value is "any
    of"; days are whole numbers. bot_task_tabs.condition checks each value against the field."""

    field: Literal[
        "status",
        "stage",
        "pipeline",
        "assigned_to",
        "asked_by",
        "waiting_on",
        "needs",
        "created_within",
        "updated_within",
        "done_within",
        "due",
        "label",
    ]
    value: int | str | list[str]


class BotTaskTab(Contract):
    """One tab over a bot's task list (backend/bot_task_tabs.py): an editable default filter, Done recently, or a
    custom filter of rows that a task must all match. `types`, `states` and `waiting_on` are Task-list tabs 2/3's
    filter, still accepted and stored as rows."""

    name: str = Field(min_length=1, max_length=40)
    builtin: Literal["needs", "active", "blocked", "done"] | None = None
    show_count: bool = True
    conditions: list[BotTaskCondition] = Field(default_factory=list, max_length=20)
    types: list[str] = Field(default_factory=list, max_length=50)
    states: list[Literal["open", "done", "closed"]] = Field(default_factory=list, max_length=3)
    waiting_on: Literal["", "me", "person", "bot"] = ""


SIDEBAR_ITEMS = 60  # pages and cards on one bot's sidebar (backend/cards.py PLACE_MAX)
SIDEBAR_WIDGETS = 5 + SIDEBAR_ITEMS  # widgets on one saved sidebar layout, its built-ins with them; a position <= this


class BotSidebarWidget(Contract):
    """One widget of a bot's sidebar: hidden, and a height in pixels it grows to at most (none: its natural height;
    Tasks: 500)."""

    id: str = Field(
        pattern=r"^(tasks|updates|files|tools|routines|(page|card):[A-Za-z0-9_.-]{1,100})$",
        description="A built-in widget, or a pinned page (page:<file id>) or card (card:<id>)",
    )
    hidden: bool = False
    height: int | None = Field(default=None, ge=80, le=2000)


class BotSidebarWidgetEdit(Contract):
    """One widget hidden or shown, or moved: a position counts every widget on the sidebar, 0 the top."""

    hidden: bool | None = None
    position: int | None = Field(default=None, ge=0, le=SIDEBAR_WIDGETS)


class BotTaskTabs(Contract):
    # No cap on how many tabs (Task-list tabs spec): the request body limit bounds one write. Leaving widgets out keeps
    # the saved ones.
    tabs: list[BotTaskTab] | None
    widgets: list[BotSidebarWidget] | None = Field(default=None, max_length=SIDEBAR_WIDGETS)


class BotTransitionCreate(Contract):
    kind: Literal["model", "machine"]
    model: ID | None = None
    effort: ID | None = None
    harness: ID | None = None
    runner_id: ID | None = None
    expected_revision: int = Field(ge=1)
    expected_generation: int = Field(default=0, ge=0)
    # Agent Ops applying a person's own request, as for a definition change (backend/app.py).
    on_behalf_of: ID | None = None

    @model_validator(mode="after")
    def exact_target(self):
        if self.kind == "model" and (not self.model or self.runner_id):
            raise ValueError("A model transition requires a model and optional effort")
        if self.kind == "machine" and (not self.runner_id or self.model or self.effort or self.harness):
            raise ValueError("A machine transition requires only runner_id")
        return self


class AccessPersonAdd(Contract):
    name: str = Field(default="", max_length=120)
    email: str = Field(min_length=3, max_length=320)
    title: str = Field(default="", max_length=120)
    team: str = Field(default="", max_length=80)
    reports_to: str = Field(default="", max_length=80)
    # Agent Ops adding the person the requester asked for: "turn" or the id of their message to it. A
    # Confirm card comes back instead of a person until the requester clicks it.
    on_behalf_of: ID | None = None


class AccessPersonEdit(Contract):
    """The owner's edits to one person. `left: false` brings back someone marked as left."""

    name: str | None = Field(default=None, max_length=120)
    email: str | None = Field(default=None, max_length=320)
    title: str | None = Field(default=None, max_length=120)
    team: str | None = Field(default=None, max_length=80)
    left: bool | None = None
    sign_in: bool | None = None  # off keeps them on the roster but refuses their sign-in and tokens
    bot_admin: bool | None = None  # the old name for role: admin
    # Owners set roles; owners and admins set what a member may do (docs/permissions.md).
    role: Literal["admin", "member"] | None = None
    create_bots: bool | None = None
    add_people: bool | Literal["default"] | None = None
    # Who this person's message bot is ("" takes it away), and the address it reads for them when that is not
    # their sign-in email (the Google Workspace may be on another domain). Together they are what lets the bot's
    # runs ask their computer for a mail token: only owners and admins set them (docs/mail.md).
    inbox_bot: str | None = Field(default=None, max_length=80)
    mailbox: str | None = Field(default=None, max_length=320)
    # Agent Ops making the change a person asked for in chat (a Confirm card for the risky ones).
    on_behalf_of: ID | None = None


class AccessLimits(Contract):
    """How many active bots one member may have."""

    member_bot_limit: int = Field(ge=0, le=1000)
    on_behalf_of: ID | None = None


class PageOwnerSet(Contract):
    """A page's owner (backend/page_owners.py): a bot's id or slug, or null for no owner (the page has no Chat)."""

    bot: str | None = None


class KeyGrantRow(Contract):
    """One row of the Tools owner's proposal (backend/key_grants.py): a key saved in the Tools chat, by name; a tool,
    by id or name; read or read_write; the bots, by slug or id."""

    key: str = Field(min_length=1, max_length=150)
    tool: str = Field(min_length=1, max_length=200)
    level: Literal["read", "read_write"] = "read"
    bots: list[str] = Field(min_length=1, max_length=10)


class KeyGrantProposal(Contract):
    """The Tools owner's proposal in its chat with a person (`thread_id`); the server builds the card from it."""

    thread_id: str = Field(min_length=1, max_length=200)
    rows: list[KeyGrantRow] = Field(min_length=1, max_length=20)
    note: str = Field(default="", max_length=500)


class PageChatCardRow(Contract):
    """One goal on a page chat's card: its title, and optionally its owner (a person or bot; the person by default) and
    the goal it serves."""

    title: str = Field(min_length=1, max_length=300)
    owner: ID | None = None
    parent_id: ID | None = None


class PageChatCard(Contract):
    """A page owner bot's card for a person who just wrote to it from that page (backend/page_chat_cards.py)."""

    page: str = Field(min_length=1, max_length=40)
    for_person: ID
    rows: list[PageChatCardRow] = Field(min_length=1, max_length=50)


class KeyGrantGrant(Contract):
    """Grant on the card: the positions of the rows kept (null: all)."""

    keep: list[int] | None = Field(default=None, max_length=20)
    # The loss preview the card showed (Needs you's `losses`): a 409 when who keeps and loses access moved since.
    seen: str | None = Field(default=None, max_length=40)
    # "original": `keep` names places on the card as it was proposed (Needs you's `at`), which a deleted tool's row
    # does not shift. Without it, a card with a row gone answers 409: read it again.
    positions: Literal["original"] | None = None


class AccessRules(Contract):
    """Team rules the owner tightens (backend/team_rules.py); only what is sent changes."""

    assistant_direct: bool | None = None
    assistant_approvals: bool | None = None
    # A Confirm card saved before the rename (#4863) still sends the rules' old names.
    agent_ops_direct: bool | None = Field(
        default=None, validation_alias=AliasChoices("agent_ops_direct", "botops_direct")
    )
    agent_ops_manages_bots: bool | None = Field(
        default=None, validation_alias=AliasChoices("agent_ops_manages_bots", "botops_manages_bots")
    )
    admin_credentials: bool | None = None
    members_store_credentials: bool | None = None
    admin_sql: bool | None = None
    member_tokens: bool | None = None
    health_monitor_reports: bool | None = None
    bot_reports_direct: bool | None = None
    bots_go_ahead: bool | None = None
    support_access: bool | None = None
    topic_fresh: bool | None = None
    managers_manage_reports: bool | None = None
    org_rule_checks: bool | None = None
    go_ahead_days: Annotated[int, Field(strict=True, ge=1, le=14)] | None = None
    task_stale_hours: Annotated[int, Field(strict=True, ge=1, le=168)] | None = None
    report_creates_per_week: Annotated[int, Field(strict=True, ge=0, le=50)] | None = None
    report_archives_per_week: Annotated[int, Field(strict=True, ge=0, le=50)] | None = None


class AccessAllowUpdate(Contract):
    """Who may join by signing in. `expected_revision` is the revision the editor read."""

    allowed: list[str] = Field(max_length=500)
    allowed_domains: list[str] = Field(max_length=100)
    expected_revision: int = Field(default=0, ge=0)


class OwnerTransfer(Contract):
    person: ID
    previous_owner_bot_admin: bool = False
    expected_revision: int = Field(default=0, ge=0)
    # The client only sends this after its confirm dialog.
    confirm: Literal[True]


class OwnerEmailChange(Contract):
    """The owner's own new sign-in address, typed twice (backend/access.py change_owner_email)."""

    email: str = Field(max_length=320)
    confirm_email: str = Field(max_length=320)
    expected_revision: int = Field(default=0, ge=0)
    # The client only sends this after its confirm dialog.
    confirm: Literal[True]
