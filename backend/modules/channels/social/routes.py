# pyright: strict
"""Use the same install Gateway connection for every social account and post."""

from typing import Annotated, Any, cast
from urllib.parse import urlencode, urlsplit

from fastapi import Path, Query, Request
from pydantic import Field

from clients import gateway as _gateway

from backend import api_routing, gateway_connection as _connection, outbound_actions
from backend.api_answers.social import (
    SocialAccounts,
    SocialConnect,
    SocialDisconnect,
    SocialMediaUpload,
    SocialPost,
    SocialPostDeletion,
    SocialPosts,
    SocialStatus,
)
from backend.api_contract import KEYLESS, api_v2, error
from backend.auth import not_in_person
from backend.deps import Injected
from backend.models_base import Contract
from backend.store import Problem

router = api_routing.router()
gateway: Any = _gateway
connection: Any = _connection
TAG = "Social"
LIMIT = 50
ResourceId = Annotated[str, Path(min_length=1, max_length=200, pattern=r"^[a-zA-Z0-9_-][a-zA-Z0-9._-]*$")]
ADMIN_ERRORS = {"403": error("An owner or admin must make this request in person")}


class Connect(Contract):
    platform: str = Field(min_length=1, max_length=50, pattern=r"^[a-zA-Z0-9_-]+$")
    redirect_url: str | None = Field(default=None, max_length=2048)


class Presign(Contract):
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=1, max_length=255)
    size: int | None = Field(default=None, ge=1)


def _admin(request: Request, deps: Injected) -> None:
    who = request.state.identity
    auth: Any = deps.auth
    if who.support or not_in_person(who) or not (who.role == "owner" or (who.role == "human" and auth.bot_admin(who))):
        raise Problem("forbidden", "Only an owner or admin can manage Social accounts and posts", 403)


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
    key = ""
    base = ""
    if not (deps.settings.demo or deps.settings.rehearsal):
        with store.read() as c:
            if path == "media/presign":
                who = request.state.identity
                if stopped := outbound_actions.bot_stopped(c, who.task_actor or who.actor):
                    raise Problem("onboarding" if "onboarding" in stopped else "bot_inactive", stopped, 409)
                if outbound_actions.company_policy(c).get("social:external") == "never":
                    raise Problem("forbidden", "The company never sends Social posts to external audiences", 403)
            key, base, _ = connection.target(c, request.app.state.vault, deps.settings)
    if not key:
        if path == "status":
            return {"configured": False, "gateway_connected": False, "profile": None, "accounts_count": 0}
        raise Problem("gateway_unconfigured", "Connect the Tico Gateway to use Social", 503)
    try:
        answer = gateway.social(key, base, method, path, body=body, timeout=_gateway.SOCIAL_TIMEOUT)
    except _gateway.GatewayError as exc:
        if exc.status == 401:
            raise Problem(exc.code, "The Tico Gateway rejected the install's credential", 502) from None
        status = exc.status if 400 <= exc.status <= 599 else 502
        raise Problem(exc.code, f"Tico Gateway could not complete the Social request ({status})", status) from None
    except ValueError:
        raise Problem("gateway_url", "The Tico Gateway URL is invalid", 503) from None
    if not isinstance(answer, dict):
        raise Problem("gateway_error", "Tico Gateway did not return a Social record", 502)
    result = cast("dict[str, Any]", answer)
    return {**result, "gateway_connected": True} if path == "status" else result


@router.get("/api/social/status")
@router.get("/api/v2/social/status", **api_v2(TAG, "getSocialStatus", "Social setup status", SocialStatus))
def status(request: Request, deps: Injected) -> dict[str, Any]:
    return _proxy(request, deps, "GET", "status")


@router.get("/api/social/accounts")
@router.get("/api/v2/social/accounts", **api_v2(TAG, "listSocialAccounts", "Connected social accounts", SocialAccounts))
def accounts(request: Request, deps: Injected) -> dict[str, Any]:
    return _proxy(request, deps, "GET", "accounts")


@router.post("/api/social/connect")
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
def connect(request: Request, deps: Injected, body: Connect) -> dict[str, Any]:
    _admin(request, deps)
    return _proxy(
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


@router.delete("/api/social/accounts/{account_id}")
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
def disconnect(request: Request, deps: Injected, account_id: ResourceId) -> dict[str, Any]:
    _admin(request, deps)
    return _proxy(request, deps, "DELETE", f"accounts/{account_id}")


@router.get("/api/social/posts")
@router.get("/api/v2/social/posts", **api_v2(TAG, "listSocialPosts", "Recent and scheduled social posts", SocialPosts))
def posts(
    request: Request,
    deps: Injected,
    status: str | None = Query(default=None, max_length=50),
    limit: int = Query(default=LIMIT, ge=1, le=LIMIT),
) -> dict[str, Any]:
    query = {"limit": str(limit)}
    if status is not None:
        query["status"] = status
    return _proxy(request, deps, "GET", "posts?" + urlencode(query))


@router.get("/api/social/posts/{post_id}")
@router.get("/api/v2/social/posts/{post_id}", **api_v2(TAG, "getSocialPost", "One social post", SocialPost))
def post(request: Request, deps: Injected, post_id: ResourceId) -> dict[str, Any]:
    return _proxy(request, deps, "GET", f"posts/{post_id}")


@router.delete("/api/social/posts/{post_id}")
@router.delete(
    "/api/v2/social/posts/{post_id}",
    **api_v2(
        TAG, "deleteSocialPost", "Delete a social post", SocialPostDeletion, responses=ADMIN_ERRORS, idempotency=KEYLESS
    ),
)
def delete_post(request: Request, deps: Injected, post_id: ResourceId) -> dict[str, Any]:
    _admin(request, deps)
    return _proxy(request, deps, "DELETE", f"posts/{post_id}")


@router.post("/api/social/media/presign")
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
def presign(request: Request, deps: Injected, body: Presign) -> dict[str, Any]:
    return _proxy(request, deps, "POST", "media/presign", body=body.model_dump(exclude_none=True))


@router.get("/api/social/analytics")
@router.get("/api/v2/social/analytics", **api_v2(TAG, "getSocialAnalytics", "Social analytics", dict[str, Any]))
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
