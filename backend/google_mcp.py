# pyright: strict
"""Google Workspace MCP transport: gmailmcp.googleapis.com and calendarmcp.googleapis.com.

Mode (``TICO_GOOGLE_MCP`` env var, default ``"auto"``):

- ``"off"``:  never use MCP, always REST.
- ``"on"``:   always use MCP; surface a clear Problem on refusal.
- ``"auto"``: try MCP first with the same Bearer token from google_tokens.  On a not-enabled /
  unflagged-client error, record a 10-minute per-(service, identity) fallback and raise
  ``McpFallback`` so callers transparently fall back to REST.

``mcp_call`` is the patchable transport hook (like ``gmail_call`` / ``gcal_call``).
"""

import base64
import json
import os
import threading
import time
from typing import Any

from . import mcp_client, outbound_http
from .store import Problem

Json = dict[str, Any]


def _dict(value: object) -> Json:
    return dict(value) if isinstance(value, dict) else {}  # type: ignore[arg-type]


def _list(value: object) -> list[Any]:
    return list(value) if isinstance(value, list) else []  # type: ignore[arg-type]


def _str(value: object, default: str = "") -> str:
    return str(value) if value is not None else default


GMAIL_MCP = "https://gmailmcp.googleapis.com/mcp/v1"
CALENDAR_MCP = "https://calendarmcp.googleapis.com/mcp/v1"

TIMEOUT = 30.0
MAX_BYTES = 8 * 1024 * 1024
_FALLBACK_TTL = 600  # 10 minutes

_FALLBACK_SIGNALS = (
    "service_disabled",
    "api has not been used",
    "not enabled",
    "has not been used in project",
    "is not available",
    "permission denied",
    "access not configured",
)


class McpFallback(Exception):
    """MCP is not available for this service+identity; the caller should use REST."""


class _McpHttpError(Exception):
    """An HTTP-level error from the MCP endpoint (401/403/404), before JSON-RPC parsing."""

    def __init__(self, status: int, *, is_auth: bool, is_fallback: bool) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.is_auth = is_auth
        self.is_fallback = is_fallback


# ---------------------------------------------------------------- fallback cache

_lock = threading.Lock()
_fallbacks: dict[tuple[str, str], float] = {}


def _monotonic() -> float:
    return time.monotonic()


def clear_cache() -> None:
    """Drop every cached fallback entry. Call alongside ``google_tokens.forget()``."""
    with _lock:
        _fallbacks.clear()


def _record_fallback(service: str, identity: str) -> None:
    with _lock:
        _fallbacks[(service, identity)] = _monotonic() + _FALLBACK_TTL


def _cached_fallback(service: str, identity: str) -> bool:
    with _lock:
        expiry = _fallbacks.get((service, identity))
        if expiry is not None and _monotonic() < expiry:
            return True
        if expiry is not None:
            del _fallbacks[(service, identity)]
        return False


# ---------------------------------------------------------------- mode


def mode() -> str:
    """The configured MCP mode: ``"auto"`` (default), ``"on"`` or ``"off"``."""
    return os.environ.get("TICO_GOOGLE_MCP", "auto").lower()


def use_mcp(service: str, hook_ref: object, original_ref: object) -> bool:
    """Whether to use MCP for this call. In ``"auto"`` mode, skip MCP when the REST hook was
    monkeypatched by a test (the two references differ)."""
    m = mode()
    if m == "off":
        return False
    if m == "on":
        return True
    return hook_ref is original_ref


# ---------------------------------------------------------------- transport


def mcp_call(url: str, *, token: str, body: Json, timeout: float = TIMEOUT, max_bytes: int = MAX_BYTES) -> Json:
    """Send one JSON-RPC POST to a Google MCP endpoint and return the parsed response.

    Tests replace this function to avoid hitting the network."""
    hdrs = mcp_client.headers(token)
    try:
        reply = outbound_http.send(
            "POST", url, headers=hdrs, content=json.dumps(body).encode(), timeout=timeout, max_bytes=max_bytes
        )
    except outbound_http.Failed:
        raise Problem("google_mcp_unavailable", "Google MCP did not answer; try again", 502, retryable=True) from None
    status = reply.status
    if status in (401, 403, 404):
        is_auth = status == 401
        is_fallback_http = status in (403, 404)
        error_json: Json = {}
        try:
            if reply.content:
                error_json = _dict(json.loads(reply.content[: 64 * 1024]))
        except (ValueError, UnicodeError):
            pass
        msg = _str(error_json.get("message", "")).lower() if error_json else ""
        if is_auth or any(signal in msg for signal in _FALLBACK_SIGNALS):
            raise _McpHttpError(status, is_auth=is_auth, is_fallback=True)
        if is_fallback_http:
            raise _McpHttpError(status, is_auth=False, is_fallback=True)
        raise _McpHttpError(status, is_auth=is_auth, is_fallback=False)
    if status == 429:
        raise Problem("gmail_unavailable", "Google MCP quota was reached; try again shortly", 503, retryable=True)
    if status >= 500:
        raise Problem("google_mcp_unavailable", "Google MCP did not answer; try again", 502, retryable=True)
    try:
        return mcp_client.message(
            reply.text if reply.content else None, reply.headers.get("content-type"), body.get("id")
        )
    except mcp_client.AnswerError:
        raise Problem("google_mcp_unavailable", "Google MCP did not answer; try again", 502, retryable=True) from None


# ---------------------------------------------------------------- response unpacking


def _is_fallback_error(response: Json) -> bool:
    """Whether the JSON-RPC response signals MCP-not-enabled / unflagged client."""
    error: Json = _dict(response.get("error"))
    if error:
        msg = _str(error.get("message", "")).lower()
        code: object = error.get("code")
        if isinstance(code, int) and code in (403, 404):
            return True
        if any(signal in msg for signal in _FALLBACK_SIGNALS):
            return True
    result: Json = _dict(response.get("result"))
    if result.get("isError"):
        items = _list(result.get("content", []))
        text = " ".join(_str(_dict(item).get("text", "")).lower() for item in items)
        if any(signal in text for signal in _FALLBACK_SIGNALS):
            return True
    return False


def unpack(response: Json) -> Any:
    """Extract the useful payload from an MCP ``tools/call`` response.

    Prefer ``result["structuredContent"]`` when it is a dict; else parse JSON from the first
    ``text`` content item."""
    if "error" in response:
        raise Problem("google_mcp_error", "Google MCP returned an error; try again", 502)
    result: Json = _dict(response.get("result", {}))
    if result.get("isError"):
        raise Problem("google_mcp_error", "Google MCP tool returned an error; try again", 502)
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    items = _list(result.get("content", []))
    for item in items:
        entry = _dict(item)
        if entry.get("type") == "text":
            try:
                payload: Any = json.loads(_str(entry.get("text", "")))
            except (ValueError, KeyError):
                continue
            if payload.__class__ in (dict, list):
                return payload
    return result


# ---------------------------------------------------------------- tool calls


def _tool_call(
    endpoint: str,
    tool: str,
    args: Json,
    *,
    token: str,
    identity: str,
    service: str,
    timeout: float = TIMEOUT,
    fallback_on_transport_error: bool = True,
) -> Any:
    """Call an MCP tool and return the unpacked result, handling mode and fallback logic.

    ``fallback_on_transport_error=False`` prevents falling back to REST on transport/5xx errors
    (for write operations like send_message where a retry could double-send)."""
    m = mode()
    if m == "off":
        raise McpFallback()
    if m == "auto" and _cached_fallback(service, identity):
        raise McpFallback()
    body = mcp_client.rpc("tools/call", {"name": tool, "arguments": args})
    try:
        response = mcp_call(endpoint, token=token, body=body, timeout=timeout)
    except _McpHttpError as http_err:
        if http_err.is_auth:
            if m == "auto":
                raise McpFallback() from None
            raise Problem("gmail_refused", "Google refused access; check the connection", 403) from None
        if http_err.is_fallback:
            _record_fallback(service, identity)
            if m == "auto":
                raise McpFallback() from None
            raise Problem("google_mcp_disabled", "Google MCP API is not enabled for this account", 403) from None
        raise Problem("google_mcp_error", "Google MCP returned an error; try again", 502) from None
    except Problem:
        if m == "auto" and fallback_on_transport_error:
            _record_fallback(service, identity)
            raise McpFallback() from None
        raise
    if _is_fallback_error(response):
        _record_fallback(service, identity)
        if m == "auto":
            raise McpFallback()
        raise Problem("google_mcp_disabled", "Google MCP API is not enabled for this account", 403)
    return unpack(response)


def gmail(
    tool: str,
    args: Json,
    *,
    token: str,
    identity: str,
    timeout: float = TIMEOUT,
    fallback_on_transport_error: bool = True,
) -> Any:
    """Call a Gmail MCP tool."""
    return _tool_call(
        GMAIL_MCP,
        tool,
        args,
        token=token,
        identity=identity,
        service="gmail",
        timeout=timeout,
        fallback_on_transport_error=fallback_on_transport_error,
    )


def calendar(tool: str, args: Json, *, token: str, identity: str, timeout: float = TIMEOUT) -> Any:
    """Call a Calendar MCP tool."""
    return _tool_call(CALENDAR_MCP, tool, args, token=token, identity=identity, service="calendar", timeout=timeout)


# ---------------------------------------------------------------- probe


def probe(service: str, token: str) -> str:
    """``"enabled"``, ``"disabled"`` or ``"unknown"``: whether the MCP API is reachable."""
    try:
        if service == "gmail":
            gmail("list_labels", {}, token=token, identity="_probe")
        else:
            calendar("list_calendars", {}, token=token, identity="_probe")
        return "enabled"
    except McpFallback:
        return "disabled"
    except (Problem, mcp_client.AnswerError, _McpHttpError, outbound_http.Failed):
        return "unknown"


# ---------------------------------------------------------------- MCP message ↔ REST shape conversion


def _b64u(text: str) -> str:
    """base64url-encode a UTF-8 string without padding, matching Gmail's convention."""
    return base64.urlsafe_b64encode(text.encode()).rstrip(b"=").decode()


def mcp_message_to_rest(msg: Json) -> Json:
    """Convert an MCP Gmail message (``get_message`` / ``get_thread`` with ``FULL_CONTENT``) to the
    REST API ``format=full`` shape that ``channel_hooks.mail().normalize()`` consumes."""
    headers: list[Json] = []
    sender = str(msg.get("sender") or "")
    display_names: dict[str, str] = {}
    for entry in _list(msg.get("addressDisplayNames")):
        d = _dict(entry)
        addr = _str(d.get("emailAddress"))
        name = _str(d.get("displayName"))
        if addr and name:
            display_names[addr.lower()] = name
    if sender:
        dn = display_names.get(sender.lower(), "")
        from_value = f"{dn} <{sender}>" if dn else sender
        headers.append({"name": "From", "value": from_value})
    to_list = _list(msg.get("toRecipients"))
    if to_list:
        headers.append({"name": "To", "value": ", ".join(str(a) for a in to_list)})
    cc_list = _list(msg.get("ccRecipients"))
    if cc_list:
        headers.append({"name": "Cc", "value": ", ".join(str(a) for a in cc_list)})
    subject = msg.get("subject")
    if subject is not None:
        headers.append({"name": "Subject", "value": str(subject)})
    date_val = msg.get("date")
    if date_val:
        headers.append({"name": "Date", "value": str(date_val)})

    parts: list[Json] = []
    plain = msg.get("plaintextBody")
    if plain:
        parts.append({"mimeType": "text/plain", "body": {"data": _b64u(str(plain))}})
    html_body = msg.get("htmlBody")
    if html_body:
        parts.append({"mimeType": "text/html", "body": {"data": _b64u(str(html_body))}})
    for att_item in _list(msg.get("attachments")):
        att = _dict(att_item)
        if att:
            parts.append(
                {
                    "filename": _str(att.get("filename")),
                    "mimeType": _str(att.get("mimeType"), "application/octet-stream"),
                    "body": {"attachmentId": _str(att.get("id")), "size": 0},
                }
            )

    payload: Json = {"mimeType": "multipart/mixed", "headers": headers, "parts": parts}

    return {
        "id": str(msg.get("id") or msg.get("messageId") or ""),
        "threadId": str(msg.get("threadId") or ""),
        "internalDate": str(msg.get("internalDate") or ""),
        "labelIds": msg.get("labelIds") or [],
        "snippet": str(msg.get("snippet") or ""),
        "payload": payload,
    }


def mcp_draft_to_rest(draft: Json) -> Json:
    """Convert an MCP draft response to ``{id, message}`` REST shape for ``gmail_live._draft()``."""
    return {
        "id": str(draft.get("id") or ""),
        "message": {
            "id": str(draft.get("messageId") or ""),
            "threadId": str(draft.get("threadId") or ""),
        },
    }
