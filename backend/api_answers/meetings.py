# pyright: strict
"""The answers of the Meetings routes (backend/modules/channels/calls/meeting_*.py, granola_mcp.py, and
backend/context_search.py's meeting search)."""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict


from ._base import answer, closed


@closed
class GranolaStatusLastErrorDetail(TypedDict):
    step: NotRequired[str]
    http_status: NotRequired[int | None]
    rpc_code: NotRequired[int | None]
    tool_error: NotRequired[bool]
    retry_after: NotRequired[int | None]
    signal: NotRequired[Literal["rate limit", "slow down", "too many requests"] | None]
    batch: NotRequired[int | None]


@answer
class GranolaStatus(TypedDict):
    mode: Literal["account", "api_key", "off"]
    connected: bool
    email: str | None
    plan_hint: Literal["free", "paid"] | None
    last_synced_at: str | None
    last_error: str | None
    imported_count: int
    needs_signin: bool
    syncing: bool
    skipped: int
    skip_reasons: dict[str, int]
    """Skipped items in the last attempt, by fixed code and step"""
    last_error_detail: GranolaStatusLastErrorDetail | None
    """Fixed facts about the last failure or skip; never provider text"""


@answer
class GranolaSignIn(TypedDict):
    state: str
    mode: str
    connected: bool
    email: str | None
    plan_hint: str | None
    last_synced_at: str | None
    last_error: str | None
    imported_count: int
    needs_signin: bool
    syncing: bool
    skipped: int
    skip_reasons: dict[str, int]
    """Skipped items in the last attempt, by fixed code and step"""
    last_error_detail: GranolaStatusLastErrorDetail | None
    """Fixed facts about the last failure or skip; never provider text"""


@answer
class GranolaDevice(TypedDict):
    user_code: str
    verification_uri: str
    verification_uri_complete: NotRequired[str]
    expires_in: int
    interval: int


@answer
class GranolaSync(TypedDict):
    state: Literal["syncing", "recent", "off", "needs_signin"]
    last_synced_at: str | None


@answer
class GranolaDisconnect(TypedDict):
    ok: bool


@answer
class MeetingSearch(TypedDict):
    results: list[Any]
    next_offset: int | None
    mode: str


@answer
class ReviewedMeetingDelivery(TypedDict):
    destination: NotRequired[str]
    status: NotRequired[str]
    task_id: NotRequired[str | None]


@answer
class ReviewedMeetingSent(TypedDict):
    task: NotRequired[str | None]
    bot: NotRequired[str | None]
    sent_by: NotRequired[str | None]


@answer
class ReviewedMeetingTurns(TypedDict):
    speaker: NotRequired[str | None]
    start_ms: NotRequired[float | None]
    text: str


@answer
class ReviewedMeetingOutcomeTasks(TypedDict):
    id: str
    title: str
    status: str


@answer
class ReviewedMeetingOutcome(TypedDict):
    bot: str | None
    task_id: str | None
    status: str
    summary: str
    updated_at: NotRequired[str]
    followups: NotRequired[int]
    completed_followups: NotRequired[int]
    open_followups: NotRequired[int]
    tasks: NotRequired[list[ReviewedMeetingOutcomeTasks]]


@answer
class ReviewedMeetingOutbox(TypedDict):
    doc: list[Any]
    task: list[Any]
    feature: list[Any]


@answer
class ReviewedMeetingParticipants(TypedDict):
    name: NotRequired[str | None]
    email: NotRequired[str | None]
    person_id: NotRequired[str | None]


@answer
class ReviewedMeetingTranscriptSourcesTurns(TypedDict):
    text: str
    start_ms: int
    end_ms: int
    speaker: str
    side: str


@answer
class ReviewedMeetingTranscriptSources(TypedDict):
    id: int
    source: str
    resource_type: Literal["call", "meeting"]
    transcript_index: int
    source_updated_at: str
    text: str
    turns: list[ReviewedMeetingTranscriptSourcesTurns]
    summary: str
    primary: bool
    """The transcript the meeting's own text came from"""


# A meeting as media.view answers it: the list, a review and the detail (which adds transcript_sources). The
# stored metadata comes first and varies by where the meeting came from, so its fields are optional; the
# fields view computes are always there.
@answer
class ReviewedMeeting(TypedDict):
    id: str
    title: str
    review_state: Literal["pending", "live", "dismissed"]
    notes: str
    """What the meeting's source wrote"""
    transcript_readable: str
    meeting_context: str
    delivery: ReviewedMeetingDelivery | None
    """Its send to a bot, if any (media.deliver)"""
    sent: NotRequired[ReviewedMeetingSent | None]
    """The task and bot it was sent to"""
    private: NotRequired[bool]
    """Only who was in it, its owner and the company's owner"""
    version: int
    """The meeting's version: a stale edit is refused"""
    turns: list[ReviewedMeetingTurns]
    can_edit: bool
    outcome: ReviewedMeetingOutcome
    outbox: ReviewedMeetingOutbox
    live_meeting_id: str | None
    kind: NotRequired[str]
    owner: NotRequired[str | None]
    started: NotRequired[str | None]
    created: NotRequired[str | None]
    duration_ms: NotRequired[float | None]
    note: NotRequired[str | None]
    """The person's own notes, edited in place"""
    preview: NotRequired[str | None]
    participants: NotRequired[list[ReviewedMeetingParticipants]]
    media_url: NotRequired[str | None]
    voice_text: NotRequired[str | None]
    transcript_sources: NotRequired[list[ReviewedMeetingTranscriptSources]]


@answer
class MeetingReviewList(TypedDict):
    meetings: list[ReviewedMeeting]
    count: int
    pending_count: int


# One place meetings come from (media.py sources): Import and Close always, then each importer that is on.
@answer
class MeetingSource(TypedDict):
    id: str
    """import, close, or an importer's source (zoom, granola...)"""
    name: str
    status: Literal["available", "needs_setup", "syncing", "delayed", "error"]
    last_succeeded_at: str | None
    last_attempt: NotRequired[str | None]
    last_import: NotRequired[str | None]
    pending: NotRequired[int]
    imported: NotRequired[int]
    error_code: NotRequired[str]
    error: NotRequired[str]
    """Why an importer fails, in words; empty when it does not"""


@answer
class MeetingSourceList(TypedDict):
    sources: list[MeetingSource]


@answer
class MeetingImporterSetup(TypedDict):
    file: str
    keys: list[str]
    doc: str


# One meeting importer and how it is doing (meeting_importers.py); the owner's Settings read.
@answer
class MeetingImporter(TypedDict):
    source: str
    name: str
    enabled: bool
    runner_id: str
    """The computer that runs it; empty when none is chosen"""
    runner_label: str
    status: Literal["off", "waiting", "syncing", "delayed", "error"]
    last_succeeded_at: str | None
    last_attempt: str | None
    last_import: str | None
    imported_total: int
    error_code: str
    error: str
    setup: MeetingImporterSetup
    """Where its credentials go on that computer: the file, its keys and the setup doc"""


@answer
class MeetingImporterComputer(TypedDict):
    id: str
    label: str
    platform: str
    online: bool
    last_seen_at: str | None


@answer
class MeetingImporterList(TypedDict):
    importers: list[MeetingImporter]
    computers: list[MeetingImporterComputer]


@answer
class MeetingImporterSaved(TypedDict):
    ok: bool


@answer
class MeetingReviewPreferences(TypedDict):
    auto_share: bool | None
    review_default: Literal["review", "auto"]
    effective_auto_share: bool


@answer
class MeetingTaskProposalAcceptedItem(TypedDict):
    id: str
    proposed_task_id: str | None
    result_ref: str | None
    status: str


@answer
class MeetingTaskProposalAccepted(TypedDict):
    item: MeetingTaskProposalAcceptedItem
    pushed: bool


@answer
class MeetingTaskLink(TypedDict):
    task_id: str
    number: int | None
    title: str
    status: str
    kind: Literal["linked", "sent", "proposal"]
    created_by: str


@answer
class MeetingTaskLinks(TypedDict):
    tasks: list[MeetingTaskLink]
    next_cursor: str | None


@answer
class MeetingTaskLinkBatchResults(TypedDict):
    status: Literal[200, 404]


@answer
class MeetingTaskLinkBatch(TypedDict):
    tasks: list[MeetingTaskLink]
    next_cursor: str | None
    results: list[MeetingTaskLinkBatchResults]


@answer
class MeetingTaskRemoved(TypedDict):
    ok: bool


# An item by id (an edit or a send) can be a legacy decision or question row: never listed, still answered.
@answer
class MeetingItem(TypedDict):
    id: str
    meeting_id: str
    section: Literal["doc", "task", "feature", "decision", "question"]
    text: str
    detail: dict[str, Any]
    quote: str
    at_ms: int | None
    status: Literal["proposed", "pushed", "dismissed"]
    version: int
    created_by: str
    updated_by: str | None
    pushed_at: str | None
    result_ref: str | None
    proposed_task_id: str | None
    created_at: str
    updated_at: str


# A listed item: the listing holds the current sections only.
@answer
class MeetingListedItem(TypedDict):
    id: str
    meeting_id: str
    section: Literal["doc", "task", "feature"]
    text: str
    detail: dict[str, Any]
    quote: str
    at_ms: int | None
    status: Literal["proposed", "pushed", "dismissed"]
    version: int
    created_by: str
    updated_by: str | None
    pushed_at: str | None
    result_ref: str | None
    proposed_task_id: str | None
    created_at: str
    updated_at: str


@answer
class MeetingItemsSections(TypedDict):
    doc: list[MeetingListedItem]
    task: list[MeetingListedItem]
    feature: list[MeetingListedItem]


@answer
class MeetingItemsCounts(TypedDict):
    proposed: int


# GET /api/v2/meetings/{rid}/items (meeting_items.listing).
@answer
class MeetingItems(TypedDict):
    id: str
    can_send: bool
    can_push: bool
    audience: list[str] | None
    """A private meeting: who may read what is sent from it; null for a team one"""
    sections: MeetingItemsSections
    counts: MeetingItemsCounts


@answer
class MeetingItemResult(TypedDict):
    item: MeetingItem


@answer
class MeetingItemSent(TypedDict):
    item: MeetingItem
    pushed: bool
    """false: it was sent before, and this is its task"""


@answer
class MeetingImportedSent(TypedDict):
    bot: str
    task: str | None


# POST /api/v2/meetings/import (backend/imports.py file_meeting).
@answer
class MeetingImported(TypedDict):
    id: str
    status: Literal["done", "deleted"]
    existing: bool
    changed: bool
    title: NotRequired[str]
    kind: NotRequired[str]
    turns: NotRequired[int]
    review_state: NotRequired[str]
    link: NotRequired[str]
    sent: NotRequired[MeetingImportedSent]
