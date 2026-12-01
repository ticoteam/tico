"""Requests about tasks (backend/models.py re-exports each): filing, changing, moving and finishing a task, its asks,
OKs, comments, questions, readers, links and relations, and the pipelines and releases they run through."""

# pyright: strict

from typing import Annotated, Any, Literal, cast

import re

from pydantic import (
    AliasChoices,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    model_validator,
)

from .models_base import (
    Text,
    ID,
    Contract,
    Attachment,
    DeferFor,
)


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
            data = {k: v for k, v in cast("dict[Any, Any]", data).items() if k != "body"}
        return data  # pyright: ignore[reportUnknownVariableType] - input of any type, as given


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
    undo: bool | None = Field(
        default=None,
        description=(
            "With to reopen, alone: the Undo of the close or the Done this caller made a moment ago. The stage visit "
            "it ended comes back as it was (its page, the OK it waited on, its holder and snooze), nobody is woken and "
            "no why is needed. A close's Undo past two minutes, or by someone else, is a plain reopen. A Done's Undo "
            "needs version, the version that Done's move answered (moved, version), still the task's; it is refused "
            "(409 task_no_undo) past two minutes, by someone else, at any other version, or once the Done reached past "
            "the task (a task that filed it woken or moved on, a dependent released, a trigger rule, webhook, "
            "automation or outside write about it)."
        ),
    )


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
        wants = {"move": {"to"}, "owner": {"owner"}, "tags": {"tags"}, "close": set[str]()}[self.action]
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
    # A Reply that answers no ❓: a Reply to a ❓'s own message otherwise answers it (`ask` is pinned from it), so a
    # comment sent again after that ❓ was answered elsewhere says so. Not with `ask`.
    no_answer: bool = False

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        """As the request's idempotency hash reads it: `no_answer` left out when not set, so a comment retried across
        the upgrade that added it hashes as it did."""
        out = super().model_dump(**kwargs)
        if not out.get("no_answer"):
            out.pop("no_answer", None)
        return out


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
