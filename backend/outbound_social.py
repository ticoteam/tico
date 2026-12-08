# pyright: strict
"""Publish social posts through the install's Gateway connection and the outbound gate."""

import json
from datetime import datetime
from typing import TYPE_CHECKING, Any, TypeGuard, cast
from urllib.parse import urlsplit

from clients import gateway as _gateway

from . import gateway_connection as _connection
from .store import Problem

if TYPE_CHECKING:
    from .outbound_actions import SafeRejection

gateway: Any = _gateway
connection: Any = _connection
CHANNEL = "social"
OPERATIONS = ("send", "post")
DEFAULTS = {"external": "ask_first", "internal": "ask_first"}
REFUSALS = (400, 401, 403, 404, 422)
RETRY_S = 60.0
# HQ can take 25 seconds to list accounts and 65 to publish. The claim expires after 120 seconds.
POST_TIMEOUT = 100


def _text(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def _platforms(payload: dict[str, Any], destination: str) -> list[dict[str, str]]:
    if "platforms" in payload:
        value = payload["platforms"]
    else:
        platform, _, account_id = destination.partition(":")
        value = [{"platform": platform, "account_id": account_id}]
    if not isinstance(value, list) or not value:
        raise Problem("validation", "Name at least one social platform and account", 422)
    platforms: list[dict[str, str]] = []
    for entry in cast("list[Any]", value):
        fields = cast("dict[str, Any]", entry) if isinstance(entry, dict) else {}
        platform, account_id = fields.get("platform"), fields.get("account_id")
        if not _text(platform) or not _text(account_id):
            raise Problem("validation", "Each social platform needs a platform and account_id", 422)
        platforms.append({"platform": platform.strip(), "account_id": account_id.strip()})
    return platforms


def _thread(data: Any, platforms: list[dict[str, str]]) -> bool:
    if not isinstance(data, dict) or any(item["platform"] != "twitter" for item in platforms):
        return False
    fields = cast("dict[str, Any]", data)
    specific = fields.get("twitter", fields)
    if not isinstance(specific, dict):
        return False
    items = cast("dict[str, Any]", specific).get("threadItems")
    if not isinstance(items, list):
        return False
    for entry in cast("list[Any]", items):
        item = cast("dict[str, Any]", entry) if isinstance(entry, dict) else {}
        media = item.get("mediaItems")
        if _text(item.get("content")) or (isinstance(media, list) and media):
            return True
    return False


def _https_media_url(value: Any) -> bool:
    if not _text(value) or any(char.isspace() or not char.isprintable() or char == "\\" for char in value):
        return False
    try:
        url = urlsplit(value)
        return url.scheme == "https" and bool(url.hostname) and url.username is None and url.port != 0
    except ValueError:
        return False


def _check_media(items: list[Any]) -> None:
    for entry in items:
        media = cast("dict[str, Any]", entry) if isinstance(entry, dict) else {}
        if (
            media.keys() != {"type", "url"}
            or media["type"] not in ("image", "video")
            or not _https_media_url(media["url"])
        ):
            raise Problem("validation", "Each social media item needs an image or video type and an HTTPS URL", 422)


def _payload(payload: dict[str, Any], destination: str) -> dict[str, Any]:
    platforms = _platforms(payload, destination)
    content = payload.get("content", "")
    if not isinstance(content, str):
        raise Problem("validation", "Social post content must be text", 422)
    body: dict[str, Any] = {"content": content, "platforms": platforms}
    for name, kind in (
        ("publish_now", bool),
        ("scheduled_for", str),
        ("timezone", str),
        ("media_items", list),
        ("platform_specific_data", dict),
        ("title", str),
    ):
        if name in payload:
            value = payload[name]
            if not isinstance(value, kind):
                raise Problem("validation", f"Invalid social post field {name}", 422)
            body[name] = value
    media = body.get("media_items", [])
    _check_media(media)
    if not (content.strip() or media or _thread(body.get("platform_specific_data"), platforms)):
        raise Problem("validation", "A social post needs content, media or threadItems for X", 422)
    if "scheduled_for" in body:
        if body.get("publish_now"):
            raise Problem("validation", "Choose immediate or scheduled publication", 422)
        try:
            scheduled: str = body["scheduled_for"]
            if len(scheduled) <= 10:
                raise ValueError
            datetime.fromisoformat(scheduled)
        except ValueError:
            raise Problem("validation", "scheduled_for must be an ISO timestamp", 422) from None
    else:
        if body.get("publish_now") is False:
            raise Problem("validation", "Scheduled publication needs scheduled_for", 422)
        body.setdefault("publish_now", True)
    return body


def prepare(
    c: Any,
    settings: Any,
    actor: str,
    destination: str,
    payload: dict[str, Any],
    *,
    operation: str,
    connection_id: str,
    task_id: str | None = None,
) -> tuple[str, str]:
    if (operation.strip() or "send") not in OPERATIONS:
        raise Problem("validation", "Social actions publish posts", 422)
    platforms = _payload(payload, destination)["platforms"]
    if len(platforms) == 1:
        target = platforms[0]
        return "external", f"{target['platform']}:{target['account_id']}"
    return "external", f"{len(platforms)} social accounts"


def dispatch(store: Any, row: Any) -> "dict[str, Any] | SafeRejection":
    from .outbound_actions import Refused, SafeRejection, vault

    if store.settings.demo or store.settings.rehearsal:
        raise Refused("Social posts are disabled in demos and rehearsals")
    try:
        with store.read() as c:
            key, base, _ = connection.target(c, vault(), store.settings)
    except Exception:  # noqa: BLE001 - a connection lookup failure happens before the post is sent
        return SafeRejection(RETRY_S, "The Tico Gateway connection could not be read")
    if not key:
        return SafeRejection(RETRY_S, "Connect the Tico Gateway to publish social posts")
    try:
        base = gateway.safe_base(base)
    except ValueError:
        raise Refused("The Tico Gateway URL is invalid") from None
    body = _payload(json.loads(row["payload"]), row["destination"])
    try:
        answer = gateway.social(key, base, "POST", "posts", body=body, idempotency_key=row["id"], timeout=POST_TIMEOUT)
    except _gateway.GatewayError as exc:
        wait = RETRY_S if exc.retry_after is None else min(exc.retry_after, 30 * 24 * 3600)
        if exc.status == 429:
            return SafeRejection(wait, "Tico Gateway rate-limited the social post")
        if exc.status == 503:
            return SafeRejection(wait, f"Tico Gateway could not accept the social post ({exc.code})")
        if exc.status in REFUSALS or (exc.status == 409 and exc.code == "idempotency_conflict"):
            raise Refused(f"Tico Gateway refused the social post ({exc.status}, {exc.code})") from None
        raise RuntimeError(f"Tico Gateway could not confirm the social post ({exc.status})") from None
    post = cast("dict[str, Any]", answer).get("post") if isinstance(answer, dict) else None
    post = cast("dict[str, Any]", post) if isinstance(post, dict) else {}
    post_id = post.get("post_id") or post.get("id")
    status = post.get("status")
    category, message = post.get("error_category"), post.get("error_message")
    if status == "failed":
        details = ": ".join(detail for detail in (category, message) if _text(detail))
        raise Refused(f"Social post failed: {details}" if details else "Social post failed")
    if not _text(post_id) or not _text(status):
        raise RuntimeError("Tico Gateway did not return a social post receipt")
    return {
        "post_id": post_id,
        "status": status,
        "platforms": post.get("platforms", []),
        "error_category": category,
        "error_message": message,
    }
