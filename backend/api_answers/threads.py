# pyright: strict
"""The answers of the Threads routes (backend/thread_api.py)."""

from __future__ import annotations

from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import Field
from typing_extensions import TypeAliasType

from ._base import ONE_OF, answer
from .conversations import ChatTaskActivity, MessageSource, PostWarning


@answer
class ThreadViewLiveCall(TypedDict):
    id: str
    live_count: int


@answer
class ThreadView(TypedDict):
    id: str
    title: str
    audience: Literal[
        "company", "team", "members", "task", "home", "shared", "personal", "participants", "meeting", "entity"
    ]
    audience_group_id: NotRequired[str | None]
    owner_id: NotRequired[str | None]
    parent_id: NotRequired[str | None]
    parent_message_id: NotRequired[str | None]
    root_id: str
    path: NotRequired[list[Any]]
    kind: NotRequired[str | None]
    task_id: NotRequired[str | None]
    created_at: NotRequired[str]
    last_message_at: NotRequired[str | None]
    archived_at: NotRequired[str | None]
    last_seq: int
    last_unread_seq: int
    me: NotRequired[dict[str, Any]]
    members: NotRequired[dict[str, Any]]
    retention_days: NotRequired[int | None]
    """Days a root keeps its messages; null keeps them for good"""
    home: NotRequired[dict[str, Any] | None]
    """Only for audience home: {actor}"""
    pinned_for_everyone: bool
    """Its root is pinned for everyone who reads it; `me.pinned` is whether it is pinned for the viewer"""
    live_call: NotRequired[ThreadViewLiveCall | None]
    """The thread's live call, or null"""
    personal_tainted: NotRequired[bool]
    """True once an Assistant thread has read a personal mailbox, calendar, or Granola source"""
    visibility_label: NotRequired[str | None]
    """Header visibility chip text for DM and Assistant threads, or null"""
    assistant: NotRequired[bool]
    """Only on one of the owner's Assistant threads: true"""
    main: NotRequired[bool]
    """Only on an Assistant thread: whether it is the owner's Main, which is never archived"""


@answer
class ThreadReaction(TypedDict):
    emoji: str
    count: int
    actors: list[Any]


@answer
class ThreadEarlier(TypedDict):
    home: str
    messages: int


@answer
class ThreadUploaded(TypedDict):
    thread: ThreadView
    message: ThreadMessage


@answer
class ThreadSidebar(TypedDict):
    attention: list[dict[str, Any]]
    threads: list[ThreadView]
    dms: list[dict[str, Any]]
    next_cursor: NotRequired[str | None]
    bot_dms: NotRequired[ThreadDmCounts]
    person_dms: NotRequired[ThreadDmCounts]


@answer
class ThreadRail(TypedDict):
    pinned: list[ThreadView]
    threads: list[ThreadView]
    catch_up: int | None
    """Catch up's count, at most 99 (first page only; null after)"""
    catch_up_ids: list[str]
    """The root ids `catch_up` counts, at most 99 (first page only; [] after): a client keeps the set from the live stream"""
    unread: NotRequired[list[ThreadRailUnread]]
    dms: ThreadDmCounts
    next_cursor: str | None
    seq: NotRequired[int]
    """The live change number this first page is as of (first page only): a stream that resumes from it (`GET /api/v2/events?after=`) carries every change since"""


@answer
class ThreadRailUnreadDmWith(TypedDict):
    actor: str
    name: str


@answer
class ThreadRailUnread(TypedDict):
    """A Catch up item the rail does not hold (a 1:1 DM, a Home, a task's thread), in Catch up's order: mentions first, then newest activity (first page only; [] after)"""

    id: str
    title: NotRequired[str]
    name: NotRequired[str]
    audience: str
    dm_with: NotRequired[list[ThreadRailUnreadDmWith]]
    dm_with_count: NotRequired[int]
    home_actor: NotRequired[str | None]
    """The bot or person whose Home it is"""
    new_count: int
    new_count_partial: bool
    """new_count stopped at the per-load budget of messages checked: the thread holds at least that many new messages the viewer may read"""
    mention: bool
    task_id: NotRequired[str | None]
    last_message_at: NotRequired[str | None]


@answer
class ThreadBrowseThreads(ThreadView):
    member_count: int


@answer
class ThreadBrowse(TypedDict):
    threads: list[ThreadBrowseThreads]
    next_cursor: str | None


@answer
class ThreadMatch(TypedDict):
    threads: list[ThreadView]
    dm: str | None
    """The viewer's open DM with the one person or bot named, or null"""


@answer
class ThreadCatchUpItems(TypedDict):
    thread: ThreadView
    new_count: int
    new_count_partial: bool
    """new_count stopped at the per-load budget of messages checked: the thread holds at least that many new messages the viewer may read"""
    mention: bool
    messages: list[ThreadMessage]
    more: int


@answer
class ThreadCatchUp(TypedDict):
    items: list[ThreadCatchUpItems]
    count: int
    """Every item across pages, at most 99"""
    next_cursor: str | None


@answer
class ThreadCatchUpCount(TypedDict):
    count: int
    """Every Catch up item, at most 99: its `count`"""
    ids: list[str]
    """The root of each item counted, in Catch up's order"""
    mentions: list[ThreadCatchUpCountMentions]
    """The roots among `ids` that mention the viewer (a mention, an ask or a reply to them), in the same order: the menu's asks"""
    dms: list[ThreadCatchUpCountDms]
    """The viewer's followed DMs (muted too) whose first other member is a person and that have something unread for them, by id, at most 99: the menu's asks"""


@answer
class ThreadSearchHits(TypedDict):
    message_id: str
    thread_id: str
    title: NotRequired[str]
    sender_id: NotRequired[str]
    created_at: NotRequired[str]
    excerpt: str
    source: NotRequired[MessageSource]


@answer
class ThreadSearch(TypedDict):
    hits: list[ThreadSearchHits]
    next_cursor: str | None


@answer
class ThreadMessage(TypedDict):
    id: str
    conversation_id: NotRequired[str]
    thread_id: str
    seq: int
    sender_id: NotRequired[str]
    recipient_id: NotRequired[str | None]
    kind: NotRequired[str]
    body: NotRequired[str | None]
    created_at: NotRequired[str]
    edited_at: NotRequired[str | None]
    revision: NotRequired[int]
    refs: NotRequired[dict[str, Any]]
    deleted: NotRequired[bool]
    root_id: NotRequired[str | None]
    origin_id: NotRequired[str | None]
    parent_message_id: NotRequired[str | None]
    depth: NotRequired[int]
    hidden: NotRequired[bool]
    clipped: NotRequired[bool]
    sub_thread: NotRequired[dict[str, Any] | None]
    """The sub-thread branching from this message: {id, count, last_seq, unread, more}"""
    in_reply_to: NotRequired[str | None]
    reply_to: NotRequired[ThreadReplyQuote | None]
    """The message this one answers (or a sub-thread message's parent): a quote, `{id, hidden: true}` when the viewer does not read it, or null"""
    routed: NotRequired[ThreadRouted | None]
    """Who routing asked to answer this message (`to` empty: nobody); null when routing never looked at it"""
    warnings: NotRequired[list[Annotated[PostWarning | str, ONE_OF]]]
    """On the answer to a post: the @mentions it reached nobody by and anyone past the unsolicited cap (objects), and writing problems (rule 7's style lint, plain words)"""
    source: NotRequired[MessageSource]


@answer
class ThreadReplyQuote(TypedDict):
    id: str
    author: NotRequired[str]
    author_name: NotRequired[str]
    excerpt: NotRequired[str]
    """Plain text, at most 120 characters"""
    hidden: NotRequired[bool]


@answer
class ThreadRoutedTo(TypedDict):
    actor: str
    name: str


@answer
class ThreadRouted(TypedDict):
    to: list[ThreadRoutedTo]


@answer
class ThreadBotStatusRowFix(TypedDict):
    label: str
    href: str


@answer
class ThreadBotStatusRow(TypedDict):
    actor: str
    name: str
    state: Literal["up_next", "cant_reply", "working", "deferred", "replied", "no_reply", "stopped"]
    """What became of the wake: waiting, stopped by something (`fix`), its run going, waiting for the agent's next turn or digest (`deferred`, optionally with `until`), or how that run ended (`replied` and `no_reply` kept a minute; `stopped` until retried, superseded or its task ends)"""
    detail: str
    since: str
    run_id: str | None
    fix: ThreadBotStatusRowFix | None
    """Where to fix what stops it (cant_reply only)"""
    message_id: str
    """The person's message here that woke it: the newest its run took, or the newest one waiting for a run"""
    wake_id: str
    """The wake of `message_id`: what a Retry names"""
    retry_id: str | None
    """`stopped` and `retryable` only: the stopped run's id, which a Retry claims; a replacement run that stops too has its own"""
    retryable: bool
    """`stopped` only: the reader may Retry it now (`POST /api/v2/wakes/{wake_id}/retry`): running it again repeats nothing and they may wake the agent here"""


@answer
class WakeRetried(TypedDict):
    wake_id: str
    retry_id: str
    job_id: str
    state: Literal["queued"]
    at: str
    replayed: NotRequired[bool]
    """A second click: the first's saved outcome"""


@answer
class ThreadBotStatus(TypedDict):
    bots: list[ThreadBotStatusRow]
    version: int
    """The seq of the root's newest status change when read (0 before any): a client drops a read older than the rows it holds"""


@answer
class ThreadReachRow(TypedDict):
    actor: str
    reason: str
    """mention, ask, dm, home, sub_thread, reply, follower or digest"""
    mode: Literal["steer", "queue", "defer", "digest"]
    defer_for: NotRequired[str | None]
    adds_reader: NotRequired[bool]


@answer
class ThreadReach(TypedDict):
    thread_id: str
    way: NotRequired[Literal["steer", "queue", "defer"]]
    reaches: list[ThreadReachRow]
    outside: list[str]


@answer
class ThreadCrumb(TypedDict):
    id: str
    title: str


@answer
class ThreadTimeline(TypedDict):
    thread: ThreadView
    breadcrumb: NotRequired[list[ThreadCrumb]]
    messages: list[dict[str, Any]]
    task_activity: NotRequired[list[ChatTaskActivity]]
    """In a person's direct chat with a bot, readable task excerpts in this page's seq window"""
    next_cursor: NotRequired[str | None]
    bot_status: NotRequired[list[ThreadBotStatusRow]]
    """First page only: the bots the root waits on, as `GET .../bot-status` gives them"""
    bot_status_version: NotRequired[int]
    """First page only: `bot_status`'s `version`"""
    read_marks: NotRequired[dict[str, int]]
    """`flat` only: the viewer's last_read_seq in the root and in each thread a message on the page is in (0: read nothing)"""


@answer
class ThreadMember(TypedDict):
    actor: str
    role: str
    added_by: NotRequired[str | None]
    created_at: NotRequired[str]


@answer
class ThreadMembers(TypedDict):
    members: list[ThreadMember]
    next_cursor: NotRequired[str | None]


@answer
class ThreadMemberChange(TypedDict):
    thread_id: str
    actor: str
    role: NotRequired[str]
    removed: NotRequired[bool]


@answer
class ThreadRead(TypedDict):
    thread_id: str
    last_read_seq: int


@answer
class ThreadReadAll(TypedDict):
    threads: int


@answer
class ThreadFollow(TypedDict):
    thread_id: str
    following: bool
    notify: NotRequired[str]


@answer
class ThreadMessageDeleted(TypedDict):
    id: str
    deleted: bool
    revision: NotRequired[int]


@answer
class ThreadDeleted(TypedDict):
    deleted: str


ThreadReactions = TypeAliasType("ThreadReactions", list[ThreadReaction])


ThreadDmCounts = TypeAliasType(
    "ThreadDmCounts",
    Annotated[
        dict[str, int],
        Field(
            description="Unread in each open DM with one teammate, by that teammate's actor (first page only; {} after)"
        ),
    ],
)


ThreadCatchUpCountMentions = answer(
    TypedDict(
        "ThreadCatchUpCountMentions",
        {
            "id": str,
            "audience": str,
            "kind": NotRequired[str | None],
            "task_id": NotRequired[str | None],
            "with": NotRequired[
                Annotated[str, Field(description="For a 1:1 DM, the other member's actor id; never a name")]
            ],
        },
    )
)


ThreadCatchUpCountDms = answer(
    TypedDict(
        "ThreadCatchUpCountDms",
        {
            "id": str,
            "with": Annotated[str, Field(description="Its first other member, a person's actor id")],
        },
    )
)
