# pyright: strict
"""Publish social posts through the install's Gateway connection and the outbound gate."""

import json
from datetime import datetime
from typing import TYPE_CHECKING, Any, TypeGuard, cast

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
    if not isinstance(data, dict) or not any(item["platform"] in ("twitter", "x") for item in platforms):
        return False
    fields = cast("dict[str, Any]", data)
    for location in (fields, fields.get("twitter"), fields.get("x")):
        if isinstance(location, dict):
            items = cast("dict[str, Any]", location).get("threadItems")
            if isinstance(items, list) and items:
                return True
    return False


def _payload(payload: dict[str, Any], destination: str) -> dict[str, Any]:
    platforms = _platforms(payload, destination)
    content = payload.get("content", "")
    data = payload.get("platform_specific_data")
    if not isinstance(content, str) or (not content.strip() and not _thread(data, platforms)):
        raise Problem("validation", "A social post needs content or threadItems for X", 422)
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
    if "scheduled_for" in body:
        try:
            scheduled: str = body["scheduled_for"]
            if len(scheduled) <= 10:
                raise ValueError
            datetime.fromisoformat(scheduled)
        except ValueError:
            raise Problem("validation", "scheduled_for must be an ISO timestamp", 422) from None
    else:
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
        answer = gateway.social(key, base, "POST", "posts", body=body, idempotency_key=row["occurrence_key"])
    except _gateway.GatewayError as exc:
        wait = RETRY_S if exc.retry_after is None else min(exc.retry_after, 30 * 24 * 3600)
        if exc.status == 429:
            return SafeRejection(wait, "Tico Gateway rate-limited the social post")
        if exc.status == 503 and exc.code == "unconfigured":
            return SafeRejection(wait, "Social posting is not configured at the Tico Gateway")
        if exc.status in REFUSALS:
            raise Refused(f"Tico Gateway refused the social post ({exc.status})") from None
        raise RuntimeError(f"Tico Gateway could not confirm the social post ({exc.status})") from None
    post = cast("dict[str, Any]", answer).get("post") if isinstance(answer, dict) else None
    post = cast("dict[str, Any]", post) if isinstance(post, dict) else {}
    if not _text(post.get("id")) or not _text(post.get("status")):
        raise RuntimeError("Tico Gateway did not return a social post receipt")
    return {"post_id": post["id"], "status": post["status"], "platforms": body["platforms"]}
