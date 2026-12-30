# pyright: strict
"""Use the same install Gateway connection for every social account and post."""

import json
from typing import Annotated, Any, Literal, cast
from urllib.parse import quote, unquote, urlencode, urlsplit

from fastapi import Path, Query, Request
from pydantic import Field

from clients import gateway as _gateway

from backend import api_routing, gateway_connection as _connection, outbound_actions, outbound_lane
from backend.api_answers.social import (
    SocialAccounts,
    SocialConnect,
    SocialDisconnect,
    SocialInboxPage,
    SocialMediaUpload,
    SocialPost,
    SocialPostDeletion,
    SocialPosts,
    SocialQueueSlots,
    SocialStatus,
)
from backend.api_contract import KEYLESS, api_v2, error
from backend.auth import not_in_person
from backend.deps import Injected
from backend.models_base import Contract
from backend.store import H, Problem

router = api_routing.router()
gateway: Any = _gateway
connection: Any = _connection
TAG = "Social"
LIMIT = 50
ResourceId = Annotated[str, Path(min_length=1, max_length=200, pattern=r"^[a-zA-Z0-9_-][a-zA-Z0-9._-]*$")]
InboxId = Annotated[str, Path(min_length=1, max_length=500, pattern=r"^[^/\\\x00-\x1f\x7f]+$")]
AccountQuery = Annotated[str, Query(min_length=1, max_length=200)]
PlatformQuery = Annotated[str, Query(min_length=1, max_length=50)]
CursorQuery = Annotated[str, Query(max_length=2048)]
PageLimit = Annotated[int, Query(ge=1, le=LIMIT)]
PostSort = Literal["scheduled-desc", "scheduled-asc", "created-desc", "created-asc"]
ADMIN_ERRORS = {"403": error("An owner or admin must make this request in person")}
MANAGER_ERRORS = {
    "403": error("An owner or admin in person, or a bot that may post on its own, must make this request"),
    "409": error("The bot cannot send"),
}


class Connect(Contract):
    platform: str = Field(min_length=1, max_length=50, pattern=r"^[a-zA-Z0-9_-]+$")
    redirect_url: str | None = Field(default=None, max_length=2048)


class Presign(Contract):
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=1, max_length=255)
    size: int | None = Field(default=None, ge=1)


class SocialPostUpdate(Contract):
    content: str | None = Field(default=None, max_length=200_000)
    scheduled_for: str | None = Field(default=None, min_length=11, max_length=64)
    timezone: str | None = Field(default=None, min_length=1, max_length=80)
    media_items: list[dict[str, Any]] | None = None
    platform_specific_data: dict[str, Any] | None = None
    platforms: list[dict[str, Any]] | None = Field(default=None, min_length=1, max_length=20)
    title: str | None = Field(default=None, max_length=500)


class WeeklySlot(Contract):
    day_of_week: int = Field(ge=0, le=6)
    time: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


class QueueSlotsUpdate(Contract):
    timezone: str = Field(min_length=1, max_length=80)
    slots: list[WeeklySlot] = Field(max_length=70)
    active: bool = True
    name: str = Field(default="", max_length=200)


def _admin(request: Request, deps: Injected) -> None:
    who = request.state.identity
    auth: Any = deps.auth
    if who.support or not_in_person(who) or not (who.role == "owner" or (who.role == "human" and auth.bot_admin(who))):
        raise Problem("forbidden", "Only an owner or admin can manage Social accounts, posts and schedules", 403)


def _check_sender(c: Any, who: Any) -> None:
    if stopped := outbound_actions.bot_stopped(c, who.task_actor or who.actor):
        raise Problem("onboarding" if "onboarding" in stopped else "bot_inactive", stopped, 409)
    if outbound_actions.company_policy(c).get("social:external") == "never":
        raise Problem("forbidden", "The company never sends Social posts to external audiences", 403)


def _manager(request: Request, deps: Injected) -> None:
    """An owner or admin in person, or a bot whose own Social posts need no OK: changing a post or the schedule skips
    the outbound gate, so a bot that has to ask first (or may not send) is refused here."""
    who = request.state.identity
    if who.role != "bot" or not_in_person(who):
        return _admin(request, deps)
    store: Any = deps.store
    with store.read() as c:
        _check_sender(c, who)
        policy = outbound_actions.decide(c, actor=who.actor, channel="social", audience="external", destination="")
    if policy["choice"] != "on_their_own":
        raise Problem("forbidden", "Ask an owner or admin: bots here post to Social only with an OK", 403)


def _record_event(deps: Injected, request: Request, action: str, target: str, detail: dict[str, Any]) -> None:
    who = getattr(request.state, "identity", None)
    actor = str(getattr(who, "actor", "") or "")
    if not actor:
        return
    with deps.store.transaction() as c:
        cast(Any, H).event(c, actor, action, target, detail)


def _redirect(public_url: str, redirect_url: str | None) -> str:
    if redirect_url is None:
        return public_url.rstrip("/") + "/settings"
    if not any(char.isspace() or not char.isprintable() or char == "\\" for char in redirect_url):
        try:
            target, own = urlsplit(redirect_url), urlsplit(public_url)
            if (
                target.scheme == own.scheme
                and target.netloc.lower() == own.netloc.lower()
                and target.hostname
                and target.username is None
                and not target.fragment
            ):
                return redirect_url
        except ValueError:
            pass
    raise Problem("validation", "The redirect URL must be on this Tico install", 422)


def _proxy(
    request: Request,
    deps: Injected,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    store: Any = deps.store
    if request.state.identity.role not in ("owner", "human", "bot"):
        raise Problem("forbidden", "Social requires a team member or bot", 403)
    if deps.settings.demo:
        if method != "GET":
            raise Problem("demo", "Social provider changes are disabled in demos", 403)
        with store.read() as c:
            record = c.execute("SELECT value FROM registry_metadata WHERE key='demo_social'").fetchone()
        if record:
            sample = cast("dict[str, dict[str, Any]]", json.loads(record["value"]))
            route = unquote(path.partition("?")[0])
            if route == "status":
                return {**sample[route], "gateway_connected": True}
            return sample.get(route, {"profile_id": "demo-social", "items": [], "pagination": None})
    key = ""
    base = ""
    if not (deps.settings.demo or deps.settings.rehearsal):
        with store.read() as c:
            if path == "media/presign" or (method == "PUT" and path.startswith("posts/")):
                _check_sender(c, request.state.identity)
            key, base, _ = connection.target(c, request.app.state.vault, deps.settings)
    if not key:
        if path == "status":
            return {"configured": False, "gateway_connected": False, "profile": None, "accounts_count": 0}
        raise Problem("gateway_unconfigured", "Connect Tico Agent Tools to use Social", 503)
    try:
        answer = gateway.social(
            key,
            base,
            method,
            path,
            body=body,
            idempotency_key=request.headers.get("Idempotency-Key") if method != "GET" else None,
            timeout=_gateway.SOCIAL_TIMEOUT,
        )
    except _gateway.GatewayError as exc:
        if exc.status == 401:
            raise Problem(exc.code, "Tico Agent Tools rejected the install's credential", 502) from None
        status = exc.status if 400 <= exc.status <= 599 else 502
        raise Problem(exc.code, f"Tico Agent Tools could not complete the Social request ({status})", status) from None
    except ValueError:
        raise Problem("gateway_url", "The Agent Tools URL is invalid", 503) from None
    if not isinstance(answer, dict):
        raise Problem("gateway_error", "Tico Agent Tools did not return a Social record", 502)
    result = cast("dict[str, Any]", answer)
    return {**result, "gateway_connected": True} if path == "status" else result


@router.get("/api/v2/social/status", **api_v2(TAG, "getSocialStatus", "Social setup status", SocialStatus))
@outbound_lane.on(outbound_lane.SOCIAL)
def status(request: Request, deps: Injected) -> dict[str, Any]:
    return _proxy(request, deps, "GET", "status")


@router.get("/api/v2/social/accounts", **api_v2(TAG, "listSocialAccounts", "Connected social accounts", SocialAccounts))
@outbound_lane.on(outbound_lane.SOCIAL)
def accounts(request: Request, deps: Injected) -> dict[str, Any]:
    return _proxy(request, deps, "GET", "accounts")


@router.post(
    "/api/v2/social/connect",
    **api_v2(
        TAG,
        "connectSocialAccount",
        "Create a social account sign-in link",
        SocialConnect,
        responses=ADMIN_ERRORS,
        idempotency=KEYLESS,
    ),
)
@outbound_lane.on(outbound_lane.SOCIAL)
def connect(request: Request, deps: Injected, body: Connect) -> dict[str, Any]:
    _admin(request, deps)
    out = _proxy(
        request,
        deps,
        "POST",
        "connect",
        body={
            "platform": body.platform,
            "redirect_url": _redirect(deps.settings.public_url, body.redirect_url),
            "welcome": True,
            "brand_name": "Tico",
        },
    )
    _record_event(deps, request, "social.connect", body.platform, {"platform": body.platform})
    return out


@router.delete(
    "/api/v2/social/accounts/{account_id}",
    **api_v2(
        TAG,
        "disconnectSocialAccount",
        "Disconnect a social account",
        SocialDisconnect,
        responses=ADMIN_ERRORS,
        idempotency=KEYLESS,
    ),
)
@outbound_lane.on(outbound_lane.SOCIAL)
def disconnect(request: Request, deps: Injected, account_id: ResourceId) -> dict[str, Any]:
    _admin(request, deps)
    out = _proxy(request, deps, "DELETE", f"accounts/{account_id}")
    _record_event(deps, request, "social.disconnect", account_id, {"account_id": account_id, "name": account_id})
    return out


@router.get("/api/v2/social/posts", **api_v2(TAG, "listSocialPosts", "Recent and scheduled social posts", SocialPosts))
@outbound_lane.on(outbound_lane.SOCIAL)
def posts(
    request: Request,
    deps: Injected,
    status: str | None = Query(default=None, max_length=50),
    from_date: str | None = Query(default=None, max_length=40),
    to_date: str | None = Query(default=None, max_length=40),
    sort: PostSort | None = None,
    cursor: CursorQuery | None = None,
    limit: int = Query(default=LIMIT, ge=1, le=LIMIT),
) -> dict[str, Any]:
    query = {"limit": str(limit)}
    for name, value in (
        ("status", status),
        ("from_date", from_date),
        ("to_date", to_date),
        ("sort", sort),
        ("cursor", cursor),
    ):
        if value is not None:
            query[name] = value
    return _proxy(request, deps, "GET", "posts?" + urlencode(query))


@router.get("/api/v2/social/posts/{post_id}", **api_v2(TAG, "getSocialPost", "One social post", SocialPost))
@outbound_lane.on(outbound_lane.SOCIAL)
def post(request: Request, deps: Injected, post_id: ResourceId) -> dict[str, Any]:
    return _proxy(request, deps, "GET", f"posts/{post_id}")


@router.delete(
    "/api/v2/social/posts/{post_id}",
    **api_v2(
        TAG,
        "deleteSocialPost",
        "Delete a social post",
        SocialPostDeletion,
        responses=MANAGER_ERRORS,
        idempotency=KEYLESS,
    ),
)
@outbound_lane.on(outbound_lane.SOCIAL)
def delete_post(request: Request, deps: Injected, post_id: ResourceId) -> dict[str, Any]:
    _manager(request, deps)
    out = _proxy(request, deps, "DELETE", f"posts/{post_id}")
    _record_event(deps, request, "social.post_delete", post_id, {"name": post_id})
    return out


@router.put(
    "/api/v2/social/posts/{post_id}",
    **api_v2(
        TAG,
        "updateSocialPost",
        "Edit or reschedule a social post",
        SocialPost,
        responses=MANAGER_ERRORS,
        idempotency=KEYLESS,
    ),
)
@outbound_lane.on(outbound_lane.SOCIAL)
def update_post(request: Request, deps: Injected, post_id: ResourceId, body: SocialPostUpdate) -> dict[str, Any]:
    _manager(request, deps)
    fields = body.model_dump(exclude_none=True)
    if not fields:
        raise Problem("validation", "Name at least one field of the post to change", 422)
    out = _proxy(request, deps, "PUT", f"posts/{post_id}", body=fields)
    _record_event(deps, request, "social.post_update", post_id, {"name": post_id, "fields": sorted(fields)})
    return out


@router.post(
    "/api/v2/social/media/presign",
    **api_v2(
        TAG,
        "presignSocialMedia",
        "Create a media upload URL",
        SocialMediaUpload,
        responses={"403": error("Company outbound policy forbids Social posting"), "409": error("The bot cannot send")},
        idempotency=KEYLESS,
    ),
)
@outbound_lane.on(outbound_lane.SOCIAL)
def presign(request: Request, deps: Injected, body: Presign) -> dict[str, Any]:
    return _proxy(request, deps, "POST", "media/presign", body=body.model_dump(exclude_none=True))


@router.get("/api/v2/social/analytics", **api_v2(TAG, "getSocialAnalytics", "Social analytics", dict[str, Any]))
@outbound_lane.on(outbound_lane.SOCIAL)
def analytics(
    request: Request,
    deps: Injected,
    platform: str | None = Query(default=None, max_length=50),
    from_date: str | None = Query(default=None, max_length=32),
    to_date: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=LIMIT, ge=1, le=100),
) -> dict[str, Any]:
    query = {"limit": str(limit)}
    for name, value in (("platform", platform), ("from_date", from_date), ("to_date", to_date)):
        if value is not None:
            query[name] = value
    return _proxy(request, deps, "GET", "analytics?" + urlencode(query))


def _inbox(
    request: Request,
    deps: Injected,
    path: str,
    account_id: str | None,
    platform: str | None,
    cursor: str | None,
    limit: int,
    **more: str | None,
) -> dict[str, Any]:
    filters = {"account_id": account_id, "platform": platform, "cursor": cursor, "limit": limit, **more}
    return _proxy(request, deps, "GET", path + "?" + urlencode({k: v for k, v in filters.items() if v is not None}))


def _resource(value: str) -> str:
    if value in (".", "..") or not value.strip():
        raise Problem("validation", "Name a valid Social resource ID", 422)
    return quote(value, safe="")


@router.get(
    "/api/v2/social/comments", **api_v2(TAG, "listSocialComments", "Social posts with comments", SocialInboxPage)
)
@outbound_lane.on(outbound_lane.SOCIAL)
def comments(
    request: Request,
    deps: Injected,
    account_id: AccountQuery | None = None,
    platform: PlatformQuery | None = None,
    cursor: CursorQuery | None = None,
    limit: PageLimit = LIMIT,
) -> dict[str, Any]:
    return _inbox(request, deps, "comments", account_id, platform, cursor, limit)


@router.get(
    "/api/v2/social/comments/{post_id}",
    **api_v2(TAG, "getSocialPostComments", "Comments on a social post", SocialInboxPage),
)
@outbound_lane.on(outbound_lane.SOCIAL)
def post_comments(
    request: Request,
    deps: Injected,
    post_id: InboxId,
    account_id: AccountQuery,
    cursor: CursorQuery | None = None,
    limit: PageLimit = LIMIT,
) -> dict[str, Any]:
    return _inbox(request, deps, f"comments/{_resource(post_id)}", account_id, None, cursor, limit)


@router.get("/api/v2/social/reviews", **api_v2(TAG, "listSocialReviews", "Social reviews", SocialInboxPage))
@outbound_lane.on(outbound_lane.SOCIAL)
def reviews(
    request: Request,
    deps: Injected,
    account_id: AccountQuery | None = None,
    platform: PlatformQuery | None = None,
    cursor: CursorQuery | None = None,
    limit: PageLimit = LIMIT,
    has_reply: bool | None = None,
) -> dict[str, Any]:
    answered = None if has_reply is None else str(has_reply).lower()
    return _inbox(request, deps, "reviews", account_id, platform, cursor, limit, has_reply=answered)


@router.get(
    "/api/v2/social/conversations",
    **api_v2(TAG, "listSocialConversations", "Social direct message conversations", SocialInboxPage),
)
@outbound_lane.on(outbound_lane.SOCIAL)
def conversations(
    request: Request,
    deps: Injected,
    account_id: AccountQuery | None = None,
    platform: PlatformQuery | None = None,
    cursor: CursorQuery | None = None,
    limit: PageLimit = LIMIT,
    status: Literal["active", "archived"] | None = None,
) -> dict[str, Any]:
    return _inbox(request, deps, "conversations", account_id, platform, cursor, limit, status=status)


@router.get(
    "/api/v2/social/conversations/{conversation_id}/messages",
    **api_v2(TAG, "listSocialMessages", "Messages in a social conversation", SocialInboxPage),
)
@outbound_lane.on(outbound_lane.SOCIAL)
def messages(
    request: Request,
    deps: Injected,
    conversation_id: InboxId,
    account_id: AccountQuery,
    cursor: CursorQuery | None = None,
    limit: PageLimit = LIMIT,
) -> dict[str, Any]:
    return _inbox(
        request, deps, f"conversations/{_resource(conversation_id)}/messages", account_id, None, cursor, limit
    )


@router.get("/api/v2/social/mentions", **api_v2(TAG, "listSocialMentions", "Social mentions", SocialInboxPage))
@outbound_lane.on(outbound_lane.SOCIAL)
def mentions(
    request: Request,
    deps: Injected,
    account_id: AccountQuery | None = None,
    platform: PlatformQuery | None = None,
    cursor: CursorQuery | None = None,
    limit: PageLimit = LIMIT,
) -> dict[str, Any]:
    return _inbox(request, deps, "mentions", account_id, platform, cursor, limit)


@router.get(
    "/api/v2/social/queue/slots",
    **api_v2(TAG, "getSocialQueueSlots", "Recurring social publishing slots", SocialQueueSlots),
)
@outbound_lane.on(outbound_lane.SOCIAL)
def queue_slots(request: Request, deps: Injected) -> dict[str, Any]:
    return _proxy(request, deps, "GET", "queue/slots")


@router.put(
    "/api/v2/social/queue/slots",
    **api_v2(
        TAG,
        "setSocialQueueSlots",
        "Set recurring social publishing slots",
        SocialQueueSlots,
        responses=MANAGER_ERRORS,
        idempotency=KEYLESS,
    ),
)
@outbound_lane.on(outbound_lane.SOCIAL)
def set_queue_slots(request: Request, deps: Injected, body: QueueSlotsUpdate) -> dict[str, Any]:
    _manager(request, deps)
    payload = body.model_dump(exclude_unset=True)
    out = _proxy(request, deps, "PUT", "queue/slots", body=payload)
    _record_event(
        deps,
        request,
        "social.queue_slots",
        body.name or "default",
        {"name": body.name or "default", "active": body.active},
    )
    return out
