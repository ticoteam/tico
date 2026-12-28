# pyright: strict
"""The answers of the Monitor routes (backend/debug_monitor.py)."""

from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

from ._base import answer

MonitorStatus = Literal[
    "ok",
    "soft_refusal",
    "hard_refusal",
    "queue_refused",
    "tool_error",
    "failed",
    "silent",
    "user_retry",
    "running",
    "queued",
]

MonitorStepState = Literal["ok", "warn", "bad", "soft"]


@answer
class MonitorCounts(TypedDict):
    activity: int
    people: int
    refusals: int
    issues: int
    capped: bool
    refusals_partial: bool


@answer
class MonitorBotOption(TypedDict):
    id: str
    name: str


@answer
class MonitorActivityItem(TypedDict):
    id: str
    message_id: str
    at: str
    person_id: str
    person_name: str
    bot_id: str
    bot_name: str
    channel: str
    status: MonitorStatus
    status_label: str
    is_issue: bool
    is_refusal: bool
    query: str
    latency_ms: int | None
    model: str
    rule: str


@answer
class MonitorActivityPage(TypedDict):
    range: Literal["24h", "7d", "30d"]
    items: list[MonitorActivityItem]
    next: str | None
    counts: MonitorCounts
    bots: list[MonitorBotOption]


@answer
class MonitorTraceStep(TypedDict):
    state: MonitorStepState
    text: str
    meta: str
    error: NotRequired[str]


@answer
class MonitorActivityDetail(TypedDict):
    id: str
    message_id: str
    at: str
    person_id: str
    person_name: str
    bot_id: str
    bot_name: str
    channel: str
    status: MonitorStatus
    status_label: str
    is_issue: bool
    is_refusal: bool
    latency_ms: int | None
    model: str
    computer: str
    query: str
    reply: str
    reply_highlight: str
    issue_title: str
    issue_body: str
    thread_link: str
    steps: list[MonitorTraceStep]
    attempt_id: str | None
    task_id: str | None
    rule: str


@answer
class MonitorPersonRow(TypedDict):
    person_id: str
    name: str
    last_active: str
    surfaces: list[str]
    queries: int
    issues: int
    refusals: int


@answer
class MonitorPeopleResponse(TypedDict):
    range: Literal["24h", "7d", "30d"]
    people: list[MonitorPersonRow]
    counts: MonitorCounts


@answer
class MonitorRefusalRow(TypedDict):
    kind: Literal["hard", "soft", "queue"]
    rule: str
    description: str
    bots: list[str]
    count: int
    stuck: int
    sample_id: str | None


@answer
class MonitorRefusalsResponse(TypedDict):
    range: Literal["24h", "7d", "30d"]
    refusals: list[MonitorRefusalRow]
    counts: MonitorCounts
