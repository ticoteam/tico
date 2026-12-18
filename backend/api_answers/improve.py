# pyright: strict
"""The answers of the Improve routes (backend/improve.py)."""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

from ._base import answer


@answer
class ImproveNode(TypedDict):
    kind: Literal["company", "pipeline", "stage", "bot", "group"]
    id: str
    name: str
    parents: list[str]
    """The nodes it hangs under, as `kind:id`: a bot on several stages is one node under each."""
    pending: int
    applied: int


@answer
class ImproveSource(TypedDict):
    ref: str
    title: str | None
    excerpt: str | None
    hidden: bool
    """True when the viewer may not read the source: only its ref is shown."""


@answer
class ImproveDiff(TypedDict):
    before: Any
    after: Any


@answer
class ImproveItemView(TypedDict):
    id: str
    scope_kind: Literal["company", "pipeline"]
    scope_id: str
    node_kind: Literal["company", "pipeline", "stage", "bot"]
    node_id: str
    object: Literal["org_rule", "stage_rule", "doc", "setting", "consider", "task"]
    op: Literal["add", "update", "retire"]
    kind: str | None
    target: str | None
    native_id: str | None
    title: str
    why: str
    status: Literal["pending", "applied", "dismissed", "undone"]
    sources: list[ImproveSource]
    diff: ImproveDiff
    before_version: int | None
    after_version: int | None
    task_id: str | None
    created_at: str
    decided_by: str | None
    decided_by_name: str | None
    decided_at: str | None
    brief_id: NotRequired[str | None]
    """The newest brief the item was in, among the briefs listed"""


@answer
class ImproveBrief(TypedDict):
    id: str
    title: str
    problem: str
    proposal: str
    seen: int
    """How many pool items back it"""
    item_ids: list[str]
    task_id: str | None
    """The task its OK is asked on"""
    status: Literal["asked", "approved", "declined", "expired"]
    asked_to: str | None
    asked_to_name: str | None
    notes: str
    """Why it was declined or expired"""
    created_at: str
    decided_at: str | None
    decided_by: str | None
    decided_by_name: str | None
    expires_at: str


@answer
class Improve(TypedDict):
    nodes: list[ImproveNode]
    items: list[ImproveItemView]
    pending: int
    applied: int
    can_decide: bool
    briefs: list[ImproveBrief]
    """Briefs asked now and those decided in the last 30 days, newest first"""
    ask_to: str | None
    """The person briefs are asked of"""
    ask_to_name: str | None


@answer
class ImproveProposed(TypedDict):
    title: str
    status: Literal["proposed", "skipped", "refused"]
    id: NotRequired[str]
    reason: NotRequired[str]


@answer
class ImprovePropose(TypedDict):
    items: list[ImproveProposed]


@answer
class ImproveItem(TypedDict):
    item: ImproveItemView


@answer
class ImproveCount(TypedDict):
    pending: int
    """The pending items the caller sees on Improve: the side rail's count"""


@answer
class ImproveBriefAsked(TypedDict):
    id: str
    task_id: str
    requirement_id: str


@answer
class ImproveBriefed(TypedDict):
    briefs: list[ImproveBriefAsked]
    dropped: list[str]


@answer
class ImproveBriefOne(TypedDict):
    brief: ImproveBrief


@answer
class ImproveSettings(TypedDict):
    ask_to: str | None
    ask_to_name: str | None
