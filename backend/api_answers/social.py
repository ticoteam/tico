# pyright: strict
"""The stable wire shapes of the Social Gateway routes."""

from typing import Any, NotRequired, TypedDict


class SocialProfile(TypedDict):
    profile_id: str
    name: str


class SocialStatus(TypedDict):
    configured: bool
    gateway_connected: bool
    profile: SocialProfile | None
    accounts_count: int


class SocialAccount(TypedDict):
    account_id: str
    platform: str
    username: str | None
    display_name: str | None
    profile_url: str | None
    profile_picture: str | None
    is_active: bool
    platform_status: str | None
    needs_reconnection: bool


class SocialAccounts(TypedDict):
    profile_id: str | None
    accounts: list[SocialAccount]


class SocialConnect(TypedDict):
    profile_id: str
    platform: str
    auth_url: str
    state: str


class SocialDisconnect(TypedDict):
    disconnected: bool
    account_id: str


class SocialMediaUpload(TypedDict):
    upload_url: str
    public_url: str
    expires_in: int


class SocialPosts(TypedDict):
    profile_id: str | None
    posts: list[dict[str, Any]]
    next_cursor: NotRequired[str | None]


class SocialPost(TypedDict):
    post: dict[str, Any]


class SocialPostDeletion(TypedDict):
    deleted: bool
    post_id: str


class SocialInboxPage(TypedDict):
    profile_id: NotRequired[str | None]
    pagination: dict[str, Any] | None
    items: list[dict[str, Any]]


class SocialQueueSlots(TypedDict):
    profile_id: str | None
    schedule: dict[str, Any] | None
    next_slots: list[str]
