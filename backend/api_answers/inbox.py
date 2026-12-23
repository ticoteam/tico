# pyright: strict
"""The answers of the Inbox routes (backend/inbox.py, backend/inbox_marks.py)."""

from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

from ._base import answer

Lane = Literal["tasks", "threads", "mail"]
Section = Literal["main", "hidden", "snoozed", "passed"]
MailStatus = Literal["ok", "unconfigured", "refused", "unavailable"]


@answer
class InboxSideChat(TypedDict):
    thread_id: str
    unread: int
    last_line: str
    last_sender: NotRequired[str]
    members: list[str]
    passed: bool
    handed_back_by: NotRequired[str]
    task_ids: NotRequired[list[str]]


@answer
class InboxPassedFrom(TypedDict):
    owner: str
    owner_name: str
    waiting: bool


@answer
class InboxRewrite(TypedDict):
    ask: str
    context: NotRequired[str]


@answer
class InboxRewriteConfig(TypedDict):
    enabled: bool
    """False is off, whatever `summarize_all` says"""
    model: str
    pool: str
    summarize_all: NotRequired[bool]
    """While enabled, true summarizes every eligible main-list item; absent (or false) only the unclear ones"""


InboxRewriteOutcome = Literal["kept", "abstain", "rejected", "no_result"]


@answer
class InboxRewriteStatus(TypedDict):
    """Recent personal-plan Inbox rewrite completion counts for the viewer's current model and config."""

    window_seconds: int
    last: InboxRewriteOutcome
    kept: int
    abstain: int
    rejected: int
    no_result: int
    """Completions where the runner returned no usable output."""


@answer
class InboxRewriteChoice(TypedDict):
    id: str
    name: str
    pools: NotRequired[list[str]]
    """On `rewrite_models`: compatible pool ids (`rewrite_pools[*].id`) that can route this model."""
    runtime: NotRequired[str]
    """On `rewrite_models` for personal subscription pools: subscription runtime (`claude`, `codex`, `antigravity`)."""


@answer
class InboxItem(TypedDict):
    item_ref: str
    """The item: `ask:<visit>:<requirement>`, `hold:<id>`, a Needs-you id, `thread:<root>` or `mail:<mailbox>:<thread>`"""
    lane: Lane
    kind: str
    """Tasks: the Needs-you kind (ask, task, paused, access, key, key_drop, goal, tico_ok, notice) or hold;
    thread; mail"""
    title: str
    line: str
    created_at: str
    item_version: str
    """What a snooze or Done holds: PUT /api/v2/inbox/marks takes it as `expected_version`"""
    section: Section
    score: float
    pinned: bool
    needs_id: NotRequired[str]
    """Tasks: the Needs-you id (GET /api/v2/needs-you?ids=)"""
    task_id: NotRequired[str]
    requirement_id: NotRequired[str]
    task_number: NotRequired[int]
    pipeline_id: NotRequired[str]
    stage_name: NotRequired[str]
    pipeline_name: NotRequired[str]
    due_at: NotRequired[str]
    snoozable: NotRequired[bool]
    snoozed_until: NotRequired[str]
    hold_id: NotRequired[str]
    href: NotRequired[str]
    thread_id: NotRequired[str]
    """Threads: the root; mail: Gmail's thread"""
    audience: NotRequired[str]
    mention: NotRequired[bool]
    """Threads: an open @ of the person, which only Done or a reply clears"""
    new_count: NotRequired[int]
    direct: NotRequired[bool]
    focus_message_id: NotRequired[str]
    """Threads: the root's newest open @ of the person, where opening the card lands; a mentions-mode channel's card
    takes its line, sender, time and version from that message"""
    reply_thread_id: NotRequired[str]
    """Threads: the sub-thread that @ is in, when it is not the root (a Slack thread reply): the card's replies post
    there"""
    matching_thread_ref: NotRequired[str]
    """Threads, Main: the item_ref of an earlier card on this page where the same person sent the same full request
    (at least 100 characters) in another thread; the web app groups the two"""
    mailbox: NotRequired[str]
    mailbox_id: NotRequired[str]
    mail_thread_id: NotRequired[str]
    msg_ids: NotRequired[list[str]]
    """Mail: the thread's unread messages, what Mark read and Archive change"""
    subject: NotRequired[str]
    list_id: NotRequired[str]
    needs_owner: NotRequired[bool]
    sender: NotRequired[str]
    """Tasks: who asked; threads: who wrote the newest message the person may read (each an actor id, absent when the
    person may not be told who); mail: the From header"""
    side: NotRequired[InboxSideChat]
    """Linked internal Team side chat for this item, folded onto the card instead of duplicating in Threads"""
    passed_from: NotRequired[InboxPassedFrom]
    """On a delegate's Threads card: who passed this item and whether they are waiting in With others"""
    hidden_by: NotRequired[str]
    """On a Hidden item: factual cue for why the person's Hide rules matched this item, "Same as <card>" for a fold,
    or a fixed rule's ("You wrote last", "No new mail in 30 days")"""
    folded_into: NotRequired[str]
    """On a Hidden item that is a duplicate: the `item_ref` of the main-list card it is folded under (Pin brings it back)"""
    rewrite: NotRequired[InboxRewrite]
    """Optional grounded one-shot summary, when opted in: of unclear free-text asks, or of every eligible item with
    `summarize_all` (then `ask` is a plain statement when nothing is asked of you)"""


@answer
class InboxLaneCounts(TypedDict):
    tasks: int
    threads: int
    mail: int


@answer
class InboxCount(TypedDict):
    main: int
    hidden: int
    snoozed: int
    passed: int
    capped: bool
    """More than 99 in the main list, or the threads walk stopped at 99 people raised: show 99+"""
    lanes: InboxLaneCounts
    mail_status: MailStatus


@answer
class InboxCounts(TypedDict):
    main: int
    hidden: int
    snoozed: int
    passed: int
    capped: bool
    lanes: InboxLaneCounts


@answer
class Inbox(TypedDict):
    items: list[InboxItem]
    next_cursor: str | None
    reset: bool
    """The cursor sent was made before Decide's answers moved the order: this is the list's first page again, and the
    pages read before it are read again from here"""
    section: Section
    lane: Literal["all", "tasks", "threads", "mail"]
    counts: InboxCounts
    mail_status: MailStatus
    partial_coverage: bool
    """A lane stopped at a read cap and may hold more than it lists"""
    ranked_by: Literal["rules", "rules_off", "default"]
    """`rules`: your Inbox Rules ordered and hid items; `rules_off`: you have rules but Decide is off, unavailable or at
    its monthly cap, so nothing is hidden; `default`: no rules, no model asked"""
    scoring: bool
    """Answers about some items are still being asked for: the Inbox reads again when they land"""
    quick: bool
    """A quick read (`quick=true`): the Tasks lane and the mail read lately with the answers already kept, no Threads lane
    and no next page, drawn while the full read runs. Its `counts` count only what it read"""
    rules: str
    previous_rules: str | None
    can_revert: bool


@answer
class InboxMarkResult(TypedDict):
    item_ref: str
    lane: Lane
    state: Literal["snoozed", "done"] | None
    until: str | None
    pinned: bool
    item_version: str | None


@answer
class InboxTidiedItem(TypedDict):
    item_ref: str
    lane: Lane
    title: str
    reason: str  # one line: why the tidy cleared it
    state: Literal["snoozed", "done"]
    until: str | None


@answer
class InboxTidied(TypedDict):
    """The daily Inbox tidy's last run (backend/inbox_daily_tidy.py): when, and the items whose mark it still holds"""

    at: str | None
    items: list[InboxTidiedItem]


@answer
class InboxRules(TypedDict):
    rules: str
    previous_rules: str | None
    can_revert: bool
    hiding: bool  # whether the rules can hide new items now
    hiding_off: (
        str | None
    )  # when not: no_rules, off, cap (the month's spend), limit (the person's hour or day), unavailable
    hiding_resumes_at: str | None  # with `limit`: when the person's window has room again
    rewrite: InboxRewriteConfig
    rewrite_models: list[InboxRewriteChoice]
    rewrite_pools: list[InboxRewriteChoice]
    rewrite_unset: NotRequired[bool]
    """True only while you have never saved a `rewrite` setting (`rewrite` is then the default); omitted once you have,
    off included"""
    rewrite_status: NotRequired[InboxRewriteStatus]
    """On GET /api/v2/inbox/rules only: recent personal-plan rewrite completion counts for your current model/config;
    omitted on PUT or when inactive or empty."""


class InboxRulesSaved(InboxRules):
    changed: bool  # false when the text was already saved: `previous_rules` is still the last real change's


InboxSourceMode = Literal["all", "mentions", "off"]
InboxSourceStatus = Literal["ok", "reconnect", "unwatched"]


@answer
class InboxSource(TypedDict):
    id: str
    """Stable source id (`<provider>:<native_id>`, e.g. `email:<mailbox_id>` or `slack:<thread_id>`)"""
    provider: str
    """Connector slug (`email`, `slack`, or any future channel provider)"""
    provider_label: str
    """Human-readable group heading for the UI"""
    name: str
    detail: str
    mode: InboxSourceMode
    modes: list[InboxSourceMode]
    """Modes this source accepts (for example `["all", "off"]` or `["mentions", "all", "off"]`)"""
    status: InboxSourceStatus


@answer
class InboxSources(TypedDict):
    sources: list[InboxSource]


@answer
class InboxPassResult(TypedDict):
    item_ref: str
    thread_id: str
    passed: bool
    members: list[str]
    task_ids: list[str]


@answer
class InboxReturnResult(TypedDict):
    thread_id: str
    returned: bool
    owner: str
