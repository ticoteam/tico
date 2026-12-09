# pyright: strict
"""The answers of the Permissions routes in the stable v2 contract (backend/permissions_view.py)."""

from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

from ._base import answer

SubjectKind = Literal["person", "bot"]
ResourceKind = Literal["bot", "task", "thread", "page", "credential", "repo", "tool", "group", "meeting"]
PermissionLevel = Literal["see", "read", "write", "manage"]


class PermissionActorSummary(TypedDict):
    actor: str
    """Canonical actor id: `human:<id>` or `bot:<id>`."""
    kind: SubjectKind
    id: str
    name: str
    role: str
    """Company role for people (`owner`, `admin`, `member`), or `bot` for bots."""
    group: str | None
    reports_to: str | None


class PermissionBotAccess(TypedDict):
    bot: str
    name: str
    mode: str
    see: bool
    read: bool
    write: bool
    manage: bool
    source: str
    chain_browser_only: bool


class PermissionCredentialGrant(TypedDict):
    id: str
    name: str
    kind: str
    tool_id: str | None
    level: str
    source: str


class PermissionToolAccess(TypedDict):
    id: str
    name: str
    kind: str
    level: str
    source: str
    can_manage: bool


class PermissionRepoAccess(TypedDict):
    full_name: str
    access: str
    source: str


class PermissionPageAccess(TypedDict):
    id: str
    title: str
    bot: str
    can_read: bool
    can_write: bool
    can_manage: bool
    source: str


class PermissionMailboxAccess(TypedDict):
    id: str
    address: str
    kind: str
    level: str
    source: str


class PermissionCalendarAccess(TypedDict):
    id: str
    name: str
    owner_type: str
    level: str
    source: str


class PermissionGroupAccess(TypedDict):
    id: str
    name: str
    member: bool
    see: bool
    read: bool
    write: bool
    manage: bool


@answer
class PermissionsSubjectView(TypedDict):
    subject: PermissionActorSummary
    inspected_via: str
    """How the caller is permitted to inspect this subject: `self`, `owner_or_admin`, or `Org chart (direct access)`."""
    chain_browser_only: bool
    caller_direct_human: bool
    manages: list[PermissionActorSummary]
    groups: list[PermissionGroupAccess]
    bots: list[PermissionBotAccess]
    credentials: list[PermissionCredentialGrant]
    tools: list[PermissionToolAccess]
    repos: list[PermissionRepoAccess]
    pages: list[PermissionPageAccess]
    mailboxes: list[PermissionMailboxAccess]
    calendars: list[PermissionCalendarAccess]


class ResourceActorEntry(TypedDict):
    actor: str
    kind: SubjectKind
    name: str
    see: bool
    read: bool
    write: bool
    manage: bool
    source: str
    chain_browser_only: bool


@answer
class PermissionsResourceView(TypedDict):
    kind: ResourceKind
    id: str
    title: str
    summary: str
    audience_mode: str
    """High-level access mode such as `everyone`, `listed`, `private`, `requests_only`, `members_only`, or `restricted`."""
    entries: list[ResourceActorEntry]
    truncated: NotRequired[bool]
    deep_link: NotRequired[str]


@answer
class PermissionsExplainView(TypedDict):
    actor: str
    kind: ResourceKind
    id: str
    action: PermissionLevel
    allowed: bool
    reason: str
    source: str
    chain_browser_only: bool


class PermissionAccessRequestItem(TypedDict):
    id: str
    subject: str
    subject_name: str
    resource_type: str
    resource_id: str
    resource_name: str
    level: str
    reason: str
    requested_by: str
    state: str
    auto_approved: bool
    created_at: str
    resolved_at: str | None
    resolved_by: str | None
    can_decide: bool
    can_grant_read_only: NotRequired[bool]
    can_take_back: NotRequired[bool]


@answer
class PermissionsRequestsView(TypedDict):
    requests: list[PermissionAccessRequestItem]
    open_count: int


@answer
class PermissionsRulesView(TypedDict):
    you: str
    can_edit_all: bool
    can_edit_admin_rules: bool
    admin_rules: list[str]
    rules: dict[str, bool | int]
    member_bot_limit: int
