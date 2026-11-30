"""The HTTP contract. Unknown fields fail validation rather than changing identity."""

from typing import Annotated, Any, Literal

import json
import re

from pydantic import (
    AfterValidator,
    AliasChoices,
    BeforeValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    StrictStr,
    ValidationError,
    WrapValidator,
    model_serializer,
    model_validator,
)


Text = Annotated[str, Field(min_length=1, max_length=200_000)]
ID = Annotated[str, Field(min_length=1, max_length=200)]
Slug = Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=80)]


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


def repo_reference(value):
    """A bot repository as the operator wrote it: a bare name, `owner/name`, or an https URL.
    The environment's GitHub owner completes a bare name when one is configured."""
    repo = str(value or "").strip()
    if any(character.isspace() for character in repo):
        raise ValueError("A repository reference cannot contain spaces")
    if "://" in repo and not repo.startswith("https://"):
        raise ValueError("A repository URL must use https")
    return repo


Repo = Annotated[str, Field(max_length=200), AfterValidator(repo_reference)]


class Contract(BaseModel):
    # defer_build: a model's validator is built when it is first used (a route's body, a model_validate), not when this
    # module is imported. The server imports about 300 of them on every start and many are only parts of others; the
    # schema, the validation and the OpenAPI document are the same either way (subclasses inherit this).
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, defer_build=True)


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


class VisualRef(Contract):
    """A file version attached to a message with the title it shows under (backend/visuals.py)."""

    ref: Annotated[StrictStr, Field(pattern=r"^[^@]+@[1-9][0-9]*$")]
    title: Annotated[StrictStr, Field(max_length=200)] = ""


Attachment = Annotated[StrictStr, Field(pattern=r"^[^@]+@[1-9][0-9]*$")] | VisualRef
# How a send reaches its bot (backend/delivery.py): steer into its running turn, queue right after it, or defer to its
# next turn there, waking it at the latest after `defer_for` (`<n>m`, `<n>h`, `<n>d` or `never`).
Delivery = Literal["steer", "queue", "defer"]
DeferFor = Annotated[str, Field(pattern=r"^(never|[1-9][0-9]{0,5}[mhd])$")]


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


Lane = Literal["company", "product"]
# A task's number: one sequence for the whole team, like one board's ticket numbers.
TaskNumber = Annotated[int, Field(ge=1, le=999_999_999)]


# A relation is a note between two tasks. A task waits on two relations: `after`, only in Merge, where it merges after
# the other task (backend/merge_order.py), and `depends_on`, in any stage, where it is blocked until the other task ends
# (backend/task_depends.py). Otherwise it waits on the tasks it filed (`parent`).
RelationKind = Literal["related", "duplicate_of", "follow_up", "after", "depends_on"]


class TaskRelationRef(Contract):
    """The new task is `kind` to the other."""

    task: ID
    kind: RelationKind = "related"


ReaderName = Annotated[str, Field(min_length=1, max_length=200)]


def one_reader_list(model: Any) -> Any:
    """`shared_with` is `readers` by the name the task read answers with, checked once both are validated: either name
    sets the list; both, naming different people, is refused; both naming the same people keeps `readers` as sent.
    Whether it was sent is `model_fields_set`: a null is refused as a list (only [] clears). `shared_with` is never
    dumped, so an idempotency hash reads the same whichever name was sent."""
    sent = model.model_fields_set
    if "shared_with" not in sent:
        return model
    if "readers" in sent:
        if sorted(model.readers) != sorted(model.shared_with):
            raise ValueError("readers and shared_with are one list, and these differ: send one of them")
        return model
    model.readers = list(model.shared_with)
    return model


# The version of the task the caller was shown. A bot's own command always carries it; a person may leave it out.
Version = Annotated[int, Field(strict=True, ge=0)]
Why = Annotated[str, Field(min_length=1, max_length=20_000)]


# Where a bot's conversation compacts, in tokens: the twelve sizes offered (backend/providers.py COMPACT_SIZES).
CompactAt = Literal[
    100_000, 150_000, 200_000, 250_000, 300_000, 400_000, 500_000, 600_000, 700_000, 800_000, 900_000, 1_000_000
]

# Claude Code's built-in output styles (`outputStyle` in its settings); Default is its own, and saves nothing
# (backend/harnesses.py OUTPUT_STYLES). Only a Claude Code turn uses it.
OutputStyle = Literal["Default", "Concise", "Explanatory", "Learning", "Proactive"]
# Codex's `model_verbosity` (backend/harnesses.py VERBOSITIES); none is the model's own. Only a Codex turn uses it.
Verbosity = Literal["low", "medium", "high"]


class TaskCreate(Contract):
    live_meeting_id: ID | None = None
    visibility: Literal['public', 'private'] | None = None
    # Publishing at creation needs explicit public text; the internal title and body are never copied.
    public_title: str | None = Field(default=None, max_length=300)
    public_summary: str | None = Field(default=None, max_length=8000)
    private: StrictBool | None = None
    title: str = Field(min_length=1, max_length=300)
    # A task has no description: `message` is its first chat message, the request, posted as the caller's own
    # (hubdb.first_message). `body` is its older name. Left out, the task is its title alone.
    body: Text | None = Field(default=None, validation_alias=AliasChoices("message", "body"))
    # Who does it. Left out, the pipeline's first stage must pick from several (backend/stage_pick.py): it picks one.
    owner: ID | None = None
    # The old Human field: until the upgrade floor passes, it sets the `human` role alone (a person; hubdb.human_roles).
    human: ID | None = None
    # The pipeline it goes in, by id; General when none is named. It starts in the pipeline's first stage.
    pipeline: ID | None = None
    # The task that files it: that task waits until this one ends. Set once, here.
    parent: ID | None = None
    due: str | None = None
    relations: list[TaskRelationRef] = Field(default_factory=list, max_length=20)
    goal_id: ID | None = None
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=50)
    lane: Lane | None = None
    labels: list[str] = Field(default_factory=list, max_length=20)
    top: bool = False
    links: list[str] = Field(default_factory=list, max_length=20)
    request_id: ID | None = None
    # An imported task's own number (a mover's).
    number: TaskNumber | None = None
    # Who else is on the task, by role: {role: [actors]} (backend/task_roles.py).
    roles: dict[str, list[str]] | None = None
    # Who else sees a private task: people, bots and group:<id>s (hubdb.set_task_readers). `shared_with` is its newer
    # name (one_reader_list).
    readers: list[ReaderName] = Field(default_factory=list, max_length=50)
    shared_with: list[ReaderName] = Field(default_factory=list, exclude=True, max_length=50)
    # Accepted and ignored until the upgrade floor passes: nobody follows a task (backend/task_followers.py).
    follow: StrictBool = False
    # With a model, the bot's own check session; review alone is a normal sub-task.
    check_model: str | None = Field(default=None, max_length=120)
    check_role: Literal["review", "check"] | None = None
    # The model a bot-owned task's runs use, with its effort and harness (backend/task_run_models.py). No model is the
    # bot's task model, then its own; an effort or harness needs a model.
    model: ID | None = None
    effort: ID | None = None
    harness: ID | None = None
    # Where its runs compact; none is the bot's (backend/task_run_models.py). It needs no model: alone it keeps the bot's.
    compact_at: CompactAt | None = None
    # Older clients' name for `private: false` from a run on a private task (app.task_create).
    from_private: StrictBool = False
    # A bot files a person's own ask (Ideas: say it once, #227): `for_actor` (`--for human:X`) is the requester, and
    # `from_message` the message the person sent it in, which the bot must read. Both or neither.
    for_actor: ID | None = None
    from_message: ID | None = None

    @model_validator(mode="after")
    def same_readers(self):
        return one_reader_list(self)

    @model_validator(mode="after")
    def for_a_person(self):
        if (self.for_actor is None) != (self.from_message is None):
            raise ValueError(
                "Name the person with for_actor and the message they asked in with from_message: both or neither"
            )
        return self

    @model_validator(mode="after")
    def review_child(self):
        if self.check_role == "review" and self.check_model is None:
            if not self.parent:
                raise ValueError("A review is a sub-task: name the task it is for as its parent")
            if not re.match(r"^review\s+[12](?:\s*:|$)", self.title.strip(), re.I):
                self.title = "Review 1: " + self.title
        return self


class TaskFile(TaskCreate):
    """POST /api/v2/tasks and its dry run (not an upload's form): a task create that may name its outside item."""

    # The outside item it is filed for: `jira:issue:<key>@<connection>`, `close:opportunity:<id>@<connection>` or
    # its URL. A task that already holds its primary link comes back instead (`found`).
    primary_link: str | None = Field(default=None, min_length=1, max_length=2000)
    # With a Jira primary link: the Jira Ready status when filed. A move
    # to another To Do status pauses the task's release close-out (backend/release_closeout.py).
    primary_status: str | None = Field(default=None, min_length=1, max_length=100)
    # The Contacts entity it is for: an id, email or domain you can see. Defaults to the known Close lead's entity.
    entity: str | None = Field(default=None, min_length=1, max_length=500)
    # Work that needs a person, with no owner named: Tico routes it (backend/routing.py), to the Support pipeline when
    # none is named. Tagged `urgent`, nobody async takes it.
    route: StrictBool = False

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        """As the request's idempotency hash reads it: `primary_link`, `primary_status` and `entity` left out when
        absent, and `route` when false, so a create retried across the upgrade that added them hashes as it did."""
        out = super().model_dump(**kwargs)
        for name in ("primary_link", "primary_status", "entity"):
            if out.get(name) is None:
                out.pop(name, None)
        if not out.get("route"):
            out.pop("route", None)
        return out


class Availability(Contract):
    """A person's availability for routed work (backend/routing.py). null clears it: their working hours decide."""

    availability: Literal["on", "async", "off"] | None = None
    # When the set value ends (ISO-8601 with a zone): then their working hours decide again.
    until: str | None = Field(default=None, max_length=40)


class TaskRunModel(Contract):
    """A task's own model (backend/task_run_models.py). An absent `model` keeps the task's and changes only the
    effort or harness named; a null `model` clears it, so the task's runs use the bot's task model again."""

    model: ID | None = Field(None, description="The model the task's runs use; null clears the task's choice")
    effort: ID | None = None
    harness: ID | None = None
    compact_at: CompactAt | None = Field(
        None, description="Where its runs compact, in tokens (one of the twelve sizes); null is the bot's again"
    )


class NoteCreate(Contract):
    """A deferred message: something for a bot's next run to know, asking nothing (backend/hubdb.py). It wakes the bot
    after `defer_for` if no run carried it by then; never when omitted."""

    to: ID
    text: Text
    defer_for: DeferFor | None = None


class TaskUpdate(Contract):
    """Field edits only. Where a task is and who has it change by its own routes: /done, /move, /owner."""

    visibility: Literal['public', 'private'] | None = None
    public_title: str | None = Field(default=None, min_length=1, max_length=300)
    public_summary: str | None = Field(default=None, max_length=8000)
    size: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    private: StrictBool | None = None
    # The version the caller was shown. A bot always sends it (task_changed without it); a person may leave it out.
    version: Version | None = None
    title: str | None = Field(default=None, min_length=1, max_length=300)
    note: str | None = Field(default=None, max_length=200_000)
    due: str | None = None
    goal_id: str | None = Field(default=None, max_length=200)  # "" takes the goal off
    entity: str | None = Field(default=None, max_length=500)  # the Contacts entity it is for; "" takes it off
    lane: Lane | None = None
    labels: list[str] | None = Field(default=None, max_length=20)
    rank: float | None = None
    number: TaskNumber | None = None  # a mover's, for a task that has none
    # Replace the people in the roles named: {role: [actors]}; [] clears one.
    roles: dict[str, list[str]] | None = None
    # The old Human field: until the upgrade floor passes, it sets the `human` role alone (a person; hubdb.human_roles);
    # "" or null takes the role off.
    human: str | None = Field(default=None, max_length=200)
    # Agent Ops applying a person's own request to a task they own or requested (backend/app.py
    # delegated_identity): checked as that person, never as Agent Ops.
    on_behalf_of: ID | None = None

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        """As the request's idempotency hash and a held edit read it: an unset `entity` left out, so an edit retried
        across the upgrade that added it hashes as it did. "" (take it off) stays. `human` is left out unless it was
        sent, and sent as null it is "" (both take the role off): a held edit that never named it replays without it,
        and a null in a held edit is one stored before this (`rule_replay_update` drops it)."""
        out = super().model_dump(**kwargs)
        if out.get("entity") is None:
            out.pop("entity", None)
        if "human" not in self.model_fields_set:
            out.pop("human", None)
        elif "human" in out and out["human"] is None:
            out["human"] = ""
        return out

    @model_validator(mode="before")
    @classmethod
    def no_description(cls, data: Any) -> Any:
        # A held update written before descriptions went carries "body": None; any text is refused.
        if isinstance(data, dict) and "body" in data:
            if data["body"] is not None:
                raise ValueError("A task has no description: say it in a message on the task instead")
            data = {k: v for k, v in data.items() if k != "body"}
        return data


class TaskDone(Contract):
    """The work of this stage is finished (H.task_done). It never pushes past anything."""

    note: str | None = Field(default=None, max_length=200_000)
    version: Version | None = None
    on_behalf_of: ID | None = None


class TaskMove(Contract):
    """`to` is next, done, closed, reopen, or a stage's id or name (H.task_move). With `to_pipeline` (another
    pipeline's id or name) it moves there (H.task_move_to): `to` names that pipeline's stage, its first when left out."""

    to: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    to_pipeline: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    why: Why | None = None
    version: Version | None = None
    on_behalf_of: ID | None = None
    # A person lets exactly this one see a private task and moves it on (the stuck card's one fix, task #392): `to` is
    # next. Refused when the task now waits on someone else (H.task_let_see).
    let_see: list[ID] | None = Field(default=None, min_length=1, max_length=50)
    # With `to` reopen: the Undo of the close this caller made a moment ago. The stage visit it ended comes back as it
    # was, its page and the OK it waited on included, and nobody is woken; past two minutes it is a plain reopen.
    undo: bool | None = None


class TaskMovePlace(Contract):
    """A stage of a pipeline, each by id or name."""

    pipeline: Annotated[str, Field(min_length=1, max_length=200)]
    stage: Annotated[str, Field(min_length=1, max_length=200)]


class TaskManyOf(Contract):
    """The tasks a write to many names: `ids`, or every open task in the stage `from` names (a board's column)."""

    ids: list[ID] | None = Field(default=None, min_length=1, max_length=500)
    from_: TaskMovePlace | None = Field(default=None, alias="from")
    why: Why | None = None
    on_behalf_of: ID | None = None

    @model_validator(mode="after")
    def one_selection(self):
        if (self.ids is None) == (self.from_ is None):
            raise ValueError("name the tasks: ids, or from (a pipeline and a stage), not both")
        return self


class TaskMoveMany(TaskManyOf):
    """Move many tasks (`POST /api/v2/tasks/move`): with `to_pipeline`, to its stage `to` (its first when left out);
    without, each in its own pipeline, as a single move's `to` says (next, done, closed, reopen or a stage)."""

    to_pipeline: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    to: Annotated[str, Field(min_length=1, max_length=200)] | None = None

    @model_validator(mode="after")
    def somewhere(self):
        if not self.to_pipeline and not self.to:
            raise ValueError("say where they go: to, or to_pipeline")
        return self


class TaskOwnerMany(TaskManyOf):
    """Give many tasks to one owner for their stage (`POST /api/v2/tasks/owner`)."""

    owner: ID


class TaskSnoozeMany(TaskManyOf):
    """Snooze many tasks in their stages (`POST /api/v2/tasks/snooze`): until a date, or with none (On ice)."""

    until: str | None = Field(default=None, min_length=10, max_length=40)


class TaskQueue(Contract):
    """Queue a task's PRs again after GitHub took them out of the merge queue (item_sources.github.requeue)."""

    version: Version | None = None
    on_behalf_of: ID | None = None


class TaskRelease(Contract):
    """Ask Tico to cut the release a task waits for, the way its In a release names (github_release.cut). `tag` names
    the tag when the repository releases from a tag."""

    tag: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    version: Version | None = None
    on_behalf_of: ID | None = None


class TaskOwner(Contract):
    """Give the task to another owner for this stage (H.task_reassign)."""

    owner: ID
    why: Why | None = None
    version: Version | None = None
    on_behalf_of: ID | None = None
    # A person overturns the stage rule that blocks this owner (Owner on the team); a bot's is refused all the same.
    set_anyway: bool = False


class TaskSnooze(Contract):
    # An ISO-8601 date (the start of that day in the team's zone) or a date-time; none is On ice.
    until: str | None = Field(default=None, min_length=10, max_length=40)
    why: Why | None = None
    version: Version | None = None
    wait_thread_id: ID | None = None
    wait_sender: ID | None = None
    wait_after_seq: int | None = Field(default=None, strict=True, gt=0, le=2**63 - 1)
    wait_provider_reply_id: ID | None = None

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        """Keep the request hash of a snooze retried across the upgrade that adds the wait fields."""
        out = super().model_dump(**kwargs)
        for name in ("wait_thread_id", "wait_sender", "wait_after_seq", "wait_provider_reply_id"):
            if out.get(name) is None:
                out.pop(name, None)
        return out

    @model_validator(mode="after")
    def customer_wait(self):
        if any((self.wait_thread_id, self.wait_sender, self.wait_after_seq, self.wait_provider_reply_id)) and (
            not (self.wait_thread_id and self.wait_sender and self.until)
            or bool(self.wait_after_seq) == bool(self.wait_provider_reply_id)
        ):
            raise ValueError("A customer wait needs a thread, sender, fallback date, and one outbound message anchor")
        return self


class TaskWhy(Contract):
    """Unsnooze, try again, or withdraw an ask: why, in a sentence."""

    why: Why | None = None


class TaskAsk(Contract):
    """Ask a person on the task for an OK of what it `show`s (H.task_ask). `answer`, a question, is a message marked ❓
    now (backend/question_marks.py): a bot's is asked as one, its line first and the older fields below as words in it,
    so a `tico` from before ❓ marks (one a computer runs until it updates) still asks; anyone else's is refused."""

    to: ID
    line: Annotated[str, Field(min_length=1, max_length=300)]
    kind: Literal["answer", "ok"] = "answer"
    show: list[Annotated[str, Field(min_length=1, max_length=400)]] = Field(default_factory=list, max_length=10)
    version: Version | None = None
    # A question's parts as clients before ❓ marks sent them, as words in its ❓. An OK refuses choices and leaves out
    # `why` and `title`, which those clients sent with every ask.
    choices: list[Annotated[str, Field(min_length=1, max_length=60)]] | None = Field(default=None, max_length=6)
    why: Annotated[str, Field(max_length=200)] | None = None
    details: list[Annotated[str, Field(max_length=160)]] | None = Field(default=None, max_length=6)
    recommend: Annotated[str, Field(max_length=60)] | None = None
    title: Annotated[str, Field(max_length=60)] | None = None


class TaskOkGive(Contract):
    """A person's own OK of exactly what they were shown: the `shown_hash` of the preview they opened."""

    shown_hash: Annotated[str, Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")]


class TaskOkAsk(Contract):
    """A bot asks a person to OK exactly `content` before it does `subject` ("<kind>:<id>", task_asks.generic)."""

    to: ID
    line: Annotated[str, Field(min_length=1, max_length=300)]
    subject: Annotated[str, Field(min_length=3, max_length=200)]
    content: Any
    show: list[Annotated[str, Field(min_length=1, max_length=400)]] = Field(default_factory=list, max_length=10)
    version: Version | None = None


class OkUse(Contract):
    """Use an OK once, for the same subject and exactly the same content it was given for."""

    subject: Annotated[str, Field(min_length=3, max_length=200)]
    content: Any
    note: Annotated[str, Field(max_length=300)] = ""


class TaskAskAnswer(Contract):
    """ok, or no (send it back, with a note) (H.task_answer).
    `page_version`: on a page, the `<file id>@<version>` the person was shown; refused when another is attached now.
    `visit_id`: on a document approval, the visit it was asked on: with `page_version`, the approval's key. A stale key
    is refused (`task_changed`) with the version submitted now in `approval`."""

    value: Annotated[str, Field(min_length=1, max_length=20_000)]
    note: str | None = Field(default=None, max_length=20_000)
    version: Version | None = None
    page_version: (
        Annotated[str, Field(pattern=r"^[^@,\s]+@[1-9][0-9]{0,8}(?:,[^@,\s]+@[1-9][0-9]{0,8})*$", max_length=8192)]
        | None
    ) = None
    visit_id: ID | None = None
    on_behalf_of: ID | None = None


class TaskPageAttach(Contract):
    """Attach a page to a page requirement of the task's stage (task_pages.attach). `requirement` is its id or name;
    `page` is page:<file id> (its newest version) or page:<file id>@<version>. `version` is the task's, as on every
    task write. `note`, `changed` (up to 5 one-line bullets) and `answered` (up to 12 "<point>: done|not done, <why>")
    are what the bot says with this version (backend/page_rounds.py); all optional. On a document approval a different
    page replaces the pages submitted to it on this visit; `add` keeps them, judged together."""

    requirement: Annotated[str, Field(min_length=1, max_length=500)]
    page: Annotated[str, Field(min_length=1, max_length=200)]
    add: bool = False
    note: str | None = Field(default=None, max_length=2000)
    changed: list[Annotated[str, Field(max_length=2000)]] | None = Field(default=None, max_length=50)
    answered: list[Annotated[str, Field(max_length=2000)]] | None = Field(default=None, max_length=50)
    version: Version | None = None
    on_behalf_of: ID | None = None


class TaskAskGive(Contract):
    """Give an ask to another person (H.task_give)."""

    to: ID
    version: Version | None = None
    on_behalf_of: ID | None = None


class TaskFilter(Contract):
    """The tasks a bulk change applies to: the filters `GET /api/v2/tasks` takes, with the same meanings."""

    owner: ID | None = None
    # Everything not this one's: the tasks whose owner is anyone else (a bot or a person), the caller's own included
    # only when named here. Refused when it names nobody (task_bulk_routes.bulk_select).
    exclude_owner: ID | None = None
    requester: ID | None = None
    status: str | None = Field(default=None, max_length=200)  # comma-separated, as the list takes it
    lane: Lane | None = None
    label: str | None = Field(default=None, max_length=200)  # a tag's key
    number: TaskNumber | None = None
    updated_since: str | None = Field(default=None, max_length=100)
    member: ID | None = None
    role: str | None = Field(default=None, max_length=100)
    snoozed: Literal["hide", "only", "all"] | None = None
    ids: list[ID] | None = Field(default=None, min_length=1, max_length=100)


class TaskBulk(Contract):
    """One change to every task `filter` selects (`POST /api/v2/task-bulk`, people only): `action` names it and its one
    field carries the value: `to` for `move` (next, done, closed, reopen, or a stage), `owner` for `owner`, `add` or
    `remove` (tags) for `tags`, none for `close`. `why` goes with each task's move, close or reassign."""

    filter: TaskFilter
    action: Literal["move", "owner", "tags", "close"]
    to: str | None = Field(default=None, min_length=1, max_length=200)
    owner: ID | None = None
    add: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default_factory=list, max_length=20)
    remove: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default_factory=list, max_length=20)
    why: str | None = Field(default=None, max_length=20_000)
    dry_run: bool = False

    @model_validator(mode="after")
    def one_change(self):
        given = {name for name in ("to", "owner") if getattr(self, name) is not None}
        if self.add or self.remove:
            given.add("tags")
        wants = {"move": {"to"}, "owner": {"owner"}, "tags": {"tags"}, "close": set()}[self.action]
        if given != wants:
            takes = {"move": "to", "owner": "owner", "tags": "add or remove", "close": "no value"}
            raise ValueError(f"action {self.action} takes {takes[self.action]} and nothing else")
        return self


class PipelineRecord(Contract):
    """A pipeline's settings record, as GET /api/v2/pipelines/{id} gives it (backend/pipeline_settings.py). It is
    checked there, whole: this model only carries it."""

    model_config = ConfigDict(extra="allow")
    settings_version: int | None = None


class PipelineRetire(Contract):
    settings_version: int | None = None
    # Where its open tasks go first (another pipeline's stage); without it a pipeline that holds one is refused.
    move_tasks_to: TaskMovePlace | None = None


class PipelineFromPreset(Contract):
    """Add a preset the company does not have (pipeline_settings.add_preset): Engineering and Product beside Features.
    `name` and `prefix` default to the preset's; give others while a pipeline in use has them."""

    preset: str
    name: str | None = None
    prefix: str | None = None


class ReleaseScheduleUpdate(Contract):
    """The team's release schedule (backend/release_schedule_routes.py); only what is sent changes. `bot` and `writer`
    name the Release Owner and Technical Writer ("" finds them by starter template)."""

    on: bool | None = None
    times: list[Annotated[str, Field(max_length=5)]] | None = Field(default=None, max_length=2)
    bot: str | None = Field(default=None, max_length=100)
    writer: str | None = Field(default=None, max_length=100)


class ReleaseNow(Contract):
    """Ask the Release Owner for a release now; `note` goes in its task."""

    note: str | None = Field(default=None, max_length=1000)


class FactoryNew(Contract):
    """A new factory (S12): a name, unique among the live ones, and what it is for."""

    name: Annotated[StrictStr, Field(min_length=1, max_length=60)]
    goal: Annotated[StrictStr, Field(max_length=200)] = ""


class FileReview(Contract):
    """A verdict given directly on one file version (`tico file review`, backend/file_reviews.py): by file id, or by a
    path and the SHA-256 of its bytes."""

    file: ID | None = None
    version: Annotated[int, Field(strict=True, ge=1)] | None = None
    path: Annotated[str, Field(max_length=1000)] | None = None
    digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    task: ID
    verdict: Literal["approve", "changes"]
    note: Annotated[str, Field(max_length=4000)] = ""


class FileVersionEdit(Contract):
    note: Annotated[StrictStr, Field(max_length=500)] | None = None


class TaskComment(Contract):
    public: bool = False
    # As MessageCreate.needs_action: a bot's comment to a bot wakes it now only when this is set.
    needs_action: bool = False
    approval_id: ID | None = None
    text: Text
    attachments: list[Attachment] = Field(default_factory=list, max_length=10)
    # How the comment reaches the task's followers and whom it @mentions (docs/tasks.md): steer into each bot's
    # running turn, queue right after it, defer to its next turn on the task (at the latest `defer_for`, 24h), or goal:
    # the task session's goal becomes the text. Omitted, it steers (D13), or defers with no deadline for a reader who
    # may not direct the task's bots.
    delivery: Literal["steer", "queue", "defer", "goal"] | None = None
    defer_for: DeferFor | None = None
    # A reply to a bot's question on this task (the ask's requirement id): written to the bot that asked, whom it
    # wakes, and the question stays open (the decision view's "Write to <bot>").
    ask: ID | None = None
    # Reply: the message on this task it answers. A person's Reply reaches its author as an @mention would (notified,
    # or an agent woken in its session); it shows under that comment.
    in_reply_to: ID | None = None
    # An agent on the task: the comment is a message in that agent's session (its session view), and wakes it.
    to: ID | None = None


class Question(Contract):
    """A bot's ❓ (backend/question_marks.py): its message to one named person, marked "needs your reply". No task is
    filed and nothing is sent for it; Needs you lists it until they reply in the chat."""

    to: ID
    text: Text
    # A question Tico answered itself (backend/ask_known.py), sent again because the answer did not cover it.
    not_known: bool = False
    # Up to three suggested answers: the person taps one (sent as their reply) or types their own.
    choices: list[Annotated[StrictStr, Field(min_length=1, max_length=60)]] = Field(default_factory=list, max_length=3)

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        """As the request's idempotency hash reads it: no `choices` left out, so a question retried across the upgrade
        that added them hashes as it did."""
        out = super().model_dump(**kwargs)
        if not out.get("choices"):
            out.pop("choices", None)
        return out


class ChatQuestion(Question):
    """A ❓ in a direct chat: the bot's chat with the person unless `conversation_id` names another it is in."""

    conversation_id: ID | None = None


class QuestionGive(Contract):
    """Give to: the person an open ❓ is for."""

    to: ID


class TaskReaders(Contract):
    """Who else sees a private task (hubdb.set_task_readers): add and remove people, bots and group:<id>s."""

    add: list[ReaderName] = Field(default_factory=list, max_length=50)
    remove: list[ReaderName] = Field(default_factory=list, max_length=50)


class TaskReaderList(Contract):
    """The whole reader list of a private task, replacing what it had. `shared_with` is its newer name."""

    readers: list[ReaderName] = Field(default_factory=list, max_length=50)
    # `readers` by its newer name (one_reader_list); never dumped.
    shared_with: list[ReaderName] = Field(default_factory=list, exclude=True, max_length=50)

    @model_validator(mode="after")
    def same_readers(self):
        return one_reader_list(self)


class TaskFollower(Contract):
    """Follow or unfollow a task (backend/task_followers.py): yourself, or `actor` when you may change the task."""

    actor: ReaderName | None = None
    following: StrictBool = True
    notify: Literal["live", "mentions", "digest", "muted"] | None = None


class TaskLink(Contract):
    url: str | None = Field(default=None, max_length=2000)
    title: str | None = Field(default=None, max_length=200)
    remove: ID | None = None
    # Only a session link is asked for by kind: its value may be a resume command, not a URL. Tico sets
    # which session is primary; a client never does.
    kind: Literal["session"] | None = None
    # A pull request link: true wakes the owner once when its checks finish, it is reviewed or it ships; false disarms.
    wake_once: bool | None = None
    # A link to a Jira issue or Close opportunity: the connection (a tool's id) it came through, so the same key in two
    # connections is two items (backend/item_sources).
    connection_id: str | None = Field(default=None, max_length=200)


class TaskRelation(Contract):
    """`{id} kind {task}`: related, duplicate_of, follow_up (it was split off or followed up from task), after (it
    merges after task: in Merge its PRs are not queued until task has merged), depends_on (it is blocked until task
    ends; with until released, until production runs the release that holds task's merged PRs). The others are
    notes."""

    task: ID
    kind: RelationKind = "related"
    remove: bool = False
    # depends_on only: it stays blocked after task is Done, until production runs a release that holds task's merged
    # PRs (backend/task_depends.py).
    until: Literal["released"] | None = None


class TaskMerge(Contract):
    """Merge `{id}` into `into` as its duplicate (docs/tasks.md, "Merge and make a subtask"). `owner`, one of the two
    owners, keeps the merged task; by default `into`'s owner keeps it."""

    into: ID
    owner: ID | None = None


class TaskParent(Contract):
    """Put `{id}` under `parent` as its subtask, after it was filed."""

    parent: ID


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
    payload: dict = Field(default_factory=dict)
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


class GoalReadBack(Contract):
    """The whole plan the owner's Assistant reads back in their chat (backend/goal_read_back.py): each change an object
    with a `kind` (goal_create, goal_update, measure_add, target_set, measure_remove, suggestion) and its fields. The
    bound is against runaway input, not a plan size (goal_read_back.MOST)."""

    changes: list[dict] = Field(min_length=1, max_length=500)


class GoalWhy(Contract):
    why: str = Field(default="", max_length=1000)  # "" clears it: the goal is not tied to the vision


# Market (backend/market.py). Reporters send prose. The Librarian (the curator) and the owner write the graph.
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
    sections: dict | None = None  # {serve, sell, proof, now, know, how, not, extra: {key: {title, body}}}, any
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
    wrong_if: dict | None = (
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
    wrong_if: dict | None = None  # {} clears it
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
    external_ids: dict = Field(default_factory=dict)
    tier: Literal["core", "lookalike", "phrase-stealer", "secondary"] | None = None
    summary: str = Field(default="", max_length=20_000)
    properties: dict = Field(default_factory=dict)
    last_verified_at: str | None = None
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    force: bool = False
    insight_id: str | None = Field(default=None, max_length=80)


class MarketEntityWrite(Contract):
    name: str | None = Field(default=None, max_length=300)
    aliases: list[str] | None = None
    external_ids: dict | None = None
    tier: Literal["core", "lookalike", "phrase-stealer", "secondary"] | None = None
    clear_tier: bool = False
    summary: str | None = Field(default=None, max_length=20_000)
    properties: dict | None = None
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
    properties: dict = Field(default_factory=dict)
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
    properties: dict | None = None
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
        for key in ("account", "weekly", "five_hour"):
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
            "model_exit_antigravity_v1",  # Antigravity turns through a plan exit (backend/plan_exits.py)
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
    # Which package started it: "runner" through the legacy runner/ package (runner/cloud_machine.py; runner/__main__.py
    # is deleted), else "runner_support". Sent once runners/desired says runner_entry; None from an older runner.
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
