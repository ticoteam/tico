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
    object: Literal["org_rule", "stage_rule", "doc", "setting", "consider"]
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


@answer
class Improve(TypedDict):
    nodes: list[ImproveNode]
    items: list[ImproveItemView]
    pending: int
    applied: int
    can_decide: bool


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
