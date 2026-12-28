# pyright: strict
"""Google Workspace MCP transport: gmailmcp.googleapis.com and calendarmcp.googleapis.com.

Mode (``TICO_GOOGLE_MCP`` env var, default ``"auto"``):

- ``"off"``:  never use MCP, always REST.
- ``"on"``:   always use MCP; surface a clear Problem on refusal.
- ``"auto"``: try MCP first with the same Bearer token from google_tokens.  On a confirmed service-wide refusal (the
  API is not enabled, the client is not flagged as an AI agent, the endpoint is missing), record a 10-minute
  per-(service, identity) fallback and raise ``McpFallback`` so callers fall back to REST.  A transport failure or
  5xx falls back for that one call only.

Every other failure ends the call with its own Problem and no REST retry: a Workspace policy block, an approval the
client cannot give, a missing item, quota, or another tool error.  Each failure is logged once on
``tico.google_mcp`` in fixed words only; provider text is mapped onto an allowlist in memory and never kept.

``mcp_call`` is the patchable transport hook (like ``gmail_call`` / ``gcal_call``).
"""

import base64
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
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


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


GMAIL_MCP = "https://gmailmcp.googleapis.com/mcp/v1"
CALENDAR_MCP = "https://calendarmcp.googleapis.com/mcp/v1"

TIMEOUT = 30.0
MAX_BYTES = 8 * 1024 * 1024
GMAIL_OPEN_HTTP_MAX_BYTES = 20 * 1024 * 1024
_FALLBACK_TTL = 600  # 10 minutes

log = logging.getLogger("tico.google_mcp")

# The only Google words a failure is ever reported with: provider text maps onto these in memory and is then dropped.
_STATUSES = frozenset(
    (
        "PERMISSION_DENIED",
        "FAILED_PRECONDITION",
        "INVALID_ARGUMENT",
        "UNAUTHENTICATED",
        "NOT_FOUND",
        "RESOURCE_EXHAUSTED",
        "UNAVAILABLE",
        "UNIMPLEMENTED",
        "INTERNAL",
    )
)
_REASONS = frozenset(
    (
        "SERVICE_DISABLED",
        "ACCESS_NOT_CONFIGURED",
        "AdminPolicyBlock",
        "MissingRequiredClientCapability",
        "UserDeniedAction",
    )
)
_SERVICE_REASONS = frozenset(("SERVICE_DISABLED", "ACCESS_NOT_CONFIGURED"))
_APPROVAL_REASONS = frozenset(("MissingRequiredClientCapability", "UserDeniedAction"))
_RESULT_TYPES = frozenset(("complete", "input_required"))
_MISSING_CLIENT_CAPABILITY = -32021
# Failures that, in auto mode, send one call to REST without turning MCP off for the mailbox.
_CALL_FALLBACKS = frozenset(("unavailable", "tool_error", "unknown_tool_error"))

# A numeric code in a Google error: gRPC codes (0-16) and the HTTP statuses Google maps them to.
_STATUS_BY_CODE = {
    3: "INVALID_ARGUMENT",
    5: "NOT_FOUND",
    7: "PERMISSION_DENIED",
    8: "RESOURCE_EXHAUSTED",
    9: "FAILED_PRECONDITION",
    12: "UNIMPLEMENTED",
    13: "INTERNAL",
    14: "UNAVAILABLE",
    16: "UNAUTHENTICATED",
    400: "INVALID_ARGUMENT",
    401: "UNAUTHENTICATED",
    403: "PERMISSION_DENIED",
    404: "NOT_FOUND",
    429: "RESOURCE_EXHAUSTED",
    500: "INTERNAL",
    501: "UNIMPLEMENTED",
    503: "UNAVAILABLE",
}

# Phrases in provider text, lowercased, and the fixed word each stands for; earlier entries win.
_REASON_TEXT = (
    ("adminpolicyblock", "AdminPolicyBlock"),
    ("admin policy", "AdminPolicyBlock"),
    ("blocked by your administrator", "AdminPolicyBlock"),
    ("missingrequiredclientcapability", "MissingRequiredClientCapability"),
    ("userdeniedaction", "UserDeniedAction"),
    ("service_disabled", "SERVICE_DISABLED"),
    ("api has not been used", "SERVICE_DISABLED"),
    ("has not been used in project", "SERVICE_DISABLED"),
    ("access_not_configured", "ACCESS_NOT_CONFIGURED"),
    ("access not configured", "ACCESS_NOT_CONFIGURED"),
)
# Service-wide refusals Google words without a reason: the API is off, or the client is not flagged as an AI agent.
_SERVICE_TEXT = ("not enabled", "not been enabled", "ai-powered agent")
_STATUS_TEXT = (
    ("permission_denied", "PERMISSION_DENIED"),
    ("permission denied", "PERMISSION_DENIED"),
    ("failed_precondition", "FAILED_PRECONDITION"),
    ("failed precondition", "FAILED_PRECONDITION"),
    ("precondition check failed", "FAILED_PRECONDITION"),
    ("invalid_argument", "INVALID_ARGUMENT"),
    ("invalid argument", "INVALID_ARGUMENT"),
    ("bad request", "INVALID_ARGUMENT"),
    ("unauthenticated", "UNAUTHENTICATED"),
    ("resource_exhausted", "RESOURCE_EXHAUSTED"),
    ("resource exhausted", "RESOURCE_EXHAUSTED"),
    ("quota exceeded", "RESOURCE_EXHAUSTED"),
    ("rate limit", "RESOURCE_EXHAUSTED"),
    ("not_found", "NOT_FOUND"),
    ("not found", "NOT_FOUND"),
    ("unimplemented", "UNIMPLEMENTED"),
    ("not implemented", "UNIMPLEMENTED"),
    ("unavailable", "UNAVAILABLE"),
    ("internal error", "INTERNAL"),
)
_TEXT_ITEMS = 8  # content items a failure's text is read from
_TEXT_CHARS = 2048  # characters read from each


class McpFallback(Exception):
    """MCP is not available for this service+identity; the caller should use REST."""


class _McpHttpError(Exception):
    """An HTTP-level error from the MCP endpoint, before JSON-RPC parsing, with the Google status and reason its body
    named (fixed words only). ``is_fallback`` marks a service-wide refusal: MCP is off for this identity."""

    def __init__(
        self,
        status: int,
        *,
        is_auth: bool = False,
        is_fallback: bool = False,
        google_status: str | None = None,
        google_reason: str | None = None,
    ) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.is_auth = is_auth
        self.is_fallback = is_fallback
        self.google_status = google_status
        self.google_reason = google_reason


@dataclass(frozen=True)
class _Failure:
    """One failed MCP call in fixed words only, for the diagnostic line and the caller's Problem."""

    classification: str
    http_status: int | None = None
    rpc_code: int | None = None
    result_type: str | None = None
    google_status: str | None = None
    google_reason: str | None = None


# ---------------------------------------------------------------- fallback cache

_FALLBACK_MAX = 512
_lock = threading.Lock()
_fallbacks: dict[tuple[str, str], float] = {}


def _monotonic() -> float:
    return time.monotonic()


def clear_cache() -> None:
    """Drop every cached fallback entry. Call alongside ``google_tokens.forget()``."""
    with _lock:
        _fallbacks.clear()


def _record_fallback(service: str, identity: str) -> None:
    now = _monotonic()
    key = (service, identity)
    with _lock:
        expired = [k for k, exp in _fallbacks.items() if exp <= now]
        for k in expired:
            del _fallbacks[k]
        _fallbacks.pop(key, None)
        _fallbacks[key] = now + _FALLBACK_TTL
        while len(_fallbacks) > _FALLBACK_MAX:
            _fallbacks.pop(next(iter(_fallbacks)))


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


# ---------------------------------------------------------------- error words


def _allowed(value: object, words: frozenset[str]) -> str | None:
    return value if isinstance(value, str) and value in words else None


def _structured(error: Json) -> tuple[str | None, str | None]:
    """The allowlisted (status, reason) a Google error object names: its ``status`` or numeric ``code``, and the
    ``reason`` of a ``google.rpc.ErrorInfo`` in ``details``."""
    status = _allowed(error.get("status"), _STATUSES)
    code = _int(error.get("code"))
    if status is None and code is not None:
        status = _STATUS_BY_CODE.get(code)
    reason = _allowed(error.get("reason"), _REASONS)
    for item in _list(error.get("details"))[:16]:
        reason = reason or _allowed(_dict(item).get("reason"), _REASONS)
    return status, reason


def _from_text(texts: list[str]) -> tuple[str | None, str | None, bool]:
    """(status, reason, service-wide) that bounded provider text stands for; the text itself goes no further."""
    text = " ".join(t[:_TEXT_CHARS] for t in texts[:_TEXT_ITEMS]).lower()
    reason = next((word for phrase, word in _REASON_TEXT if phrase in text), None)
    status = next((word for phrase, word in _STATUS_TEXT if phrase in text), None)
    return status, reason, any(phrase in text for phrase in _SERVICE_TEXT)


def _words(objects: list[Json], texts: list[str]) -> tuple[str | None, str | None, bool]:
    """The first structured status and reason among ``objects``, filled in from ``texts`` where they name none."""
    status: str | None = None
    reason: str | None = None
    for obj in objects:
        found_status, found_reason = _structured(obj)
        status, reason = status or found_status, reason or found_reason
    text_status, text_reason, service = _from_text(texts)
    return status or text_status, reason or text_reason, service


def _http_words(content: bytes) -> tuple[str | None, str | None, bool]:
    """The words of a Google HTTP error body: ``{"error": {code, status, message, details}}`` or flat ``{message}``."""
    try:
        body = _dict(json.loads(content[: 64 * 1024])) if content else {}
    except (ValueError, UnicodeError):
        return None, None, False
    nested = _dict(body.get("error"))
    return _words([nested, body], [_str(nested.get("message")), _str(body.get("message"))])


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
    if status >= 400:
        google_status, google_reason, _service = _http_words(reply.content)
        # A 403 or 404 means MCP is off for this identity, unless the body names a policy, approval or quota refusal.
        refused = status in (403, 404) and google_status != "RESOURCE_EXHAUSTED"
        policy = google_reason == "AdminPolicyBlock" or google_reason in _APPROVAL_REASONS
        raise _McpHttpError(
            status,
            is_auth=status == 401,
            is_fallback=status == 401 or (refused and not policy),
            google_status=google_status,
            google_reason=google_reason,
        )
    try:
        return mcp_client.message(
            reply.text if reply.content else None, reply.headers.get("content-type"), body.get("id")
        )
    except mcp_client.AnswerError:
        raise Problem("google_mcp_unavailable", "Google MCP did not answer; try again", 502, retryable=True) from None


# ---------------------------------------------------------------- response classification


def _http_failure(err: _McpHttpError) -> _Failure:
    reason = err.google_reason
    if err.is_auth:
        kind = "auth"
    elif reason == "AdminPolicyBlock":
        kind = "policy_blocked"
    elif reason in _APPROVAL_REASONS:
        kind = "approval_required"
    elif err.is_fallback:
        kind = "service_disabled"
    elif err.status == 429 or err.google_status == "RESOURCE_EXHAUSTED":
        kind = "quota"
    elif err.status >= 500:
        kind = "unavailable"
    else:
        kind = "http_error"
    return _Failure(kind, http_status=err.status, google_status=err.google_status, google_reason=reason)


def _classify(response: Json, *, allow_text: bool = True) -> _Failure | None:
    """The failure a ``tools/call`` answer carries, or None when it is a result to unpack.

    ``input_required`` is never a result; a JSON-RPC ``error`` and an ``isError`` result are read for their Google
    ``google.com/error`` metadata first and their text second (unless ``allow_text=False`` for writes)."""
    result = _dict(response.get("result"))
    result_type = _allowed(result.get("resultType"), _RESULT_TYPES)
    if result_type == "input_required":
        return _Failure("input_required", result_type=result_type)
    if "error" in response:
        error = _dict(response.get("error"))
        data = _dict(error.get("data"))
        rpc_code = _int(error.get("code"))
        texts = [_str(error.get("message")), _str(data.get("message"))] if allow_text else []
        status, reason, service = _words([_dict(data.get("google.com/error")), data, error], texts)
        kind = _kind(status, reason, service, rpc_code=rpc_code, is_rpc=True)
        return _Failure(kind, rpc_code=rpc_code, result_type=result_type, google_status=status, google_reason=reason)
    if result.get("isError"):
        meta = _dict(_dict(result.get("_meta")).get("google.com/error"))
        texts = (
            [_str(_dict(item).get("text")) for item in _list(result.get("content"))[:_TEXT_ITEMS]] if allow_text else []
        )
        status, reason, service = _words([meta], texts)
        kind = _kind(status, reason, service, rpc_code=None, is_rpc=False)
        return _Failure(kind, result_type=result_type, google_status=status, google_reason=reason)
    return None


def _kind(status: str | None, reason: str | None, service: bool, *, rpc_code: int | None, is_rpc: bool) -> str:
    if reason == "AdminPolicyBlock":
        return "policy_blocked"
    if reason in _APPROVAL_REASONS or rpc_code == _MISSING_CLIENT_CAPABILITY:
        return "approval_required"
    if reason in _SERVICE_REASONS or service:
        return "service_disabled"
    if is_rpc and rpc_code in (403, 404):
        return "service_disabled"
    if status == "NOT_FOUND" and not is_rpc:
        return "not_found"
    if status == "RESOURCE_EXHAUSTED" or rpc_code == 429:
        return "quota"
    if status == "UNAVAILABLE":
        return "unavailable"
    if is_rpc:
        return "rpc_error"
    return "tool_error" if status or reason else "unknown_tool_error"


def _is_fallback_error(response: Json, *, allow_text: bool = True) -> bool:
    """Whether the JSON-RPC response is a confirmed service-wide refusal: MCP not enabled or an unflagged client."""
    failure = _classify(response, allow_text=allow_text)
    return failure is not None and failure.classification == "service_disabled"


def unpack(response: Json, tool: str = "") -> Any:
    """Extract the useful payload from an MCP ``tools/call`` response; a failure raises its Problem."""
    failure = _classify(response)
    if failure is not None:
        raise _problem(failure, tool)
    return _payload(response)


def _payload(response: Json) -> Any:
    """Prefer ``result["structuredContent"]`` when it is a dict; else parse JSON from the first ``text`` content item."""
    result: Json = _dict(response.get("result", {}))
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


def _extra(failure: _Failure, tool: str) -> Json:
    found: Json = {"mcp_tool": tool, "mcp_classification": failure.classification}
    if failure.google_status:
        found["mcp_status"] = failure.google_status
    if failure.google_reason:
        found["mcp_reason"] = failure.google_reason
    return found


def _problem(failure: _Failure, tool: str) -> Problem:
    """The Problem a failure ends its call with when there is no REST fallback. Only fixed words reach it."""
    kind, extra = failure.classification, _extra(failure, tool)
    if kind == "policy_blocked":
        detail = (
            "Google Workspace policy blocked this MCP request (AdminPolicyBlock); check Workspace Admin agent settings"
        )
        return Problem("google_mcp_policy_blocked", detail, 403, extra=extra)
    if kind in ("approval_required", "input_required"):
        detail = "Google MCP requires interactive approval for this action"
        return Problem("google_mcp_approval_required", detail, 403, extra=extra)
    if kind == "service_disabled":
        return Problem("google_mcp_disabled", "Google MCP API is not enabled for this account", 403, extra=extra)
    if kind == "auth":
        return Problem("gmail_refused", "Google refused access; check the connection", 403)
    if kind == "not_found":
        return Problem("not_found", "Google could not find that item", 404, extra=extra)
    if kind == "quota":
        extra["mcp_status"] = "RESOURCE_EXHAUSTED"
        return Problem(
            "gmail_unavailable", "Google MCP quota was reached; try again shortly", 503, retryable=True, extra=extra
        )
    if kind == "unavailable":
        return Problem("google_mcp_unavailable", "Google MCP did not answer; try again", 502, retryable=True)
    tag = failure.google_reason or failure.google_status
    if kind in ("tool_error", "unknown_tool_error"):
        what = "Google MCP tool returned an error"
    else:
        what = "Google MCP returned an error"
    detail = f"{what} ({tag}); try again" if tag else f"{what}; try again"
    return Problem("google_mcp_error", detail, 502, extra=extra)


def _report(failure: _Failure, service: str, tool: str, started: float) -> None:
    log.warning(
        "Google MCP call failed: service=%s tool=%s http_status=%s rpc_code=%s result_type=%s google_status=%s "
        "google_reason=%s classification=%s duration_ms=%d",
        service,
        tool,
        failure.http_status,
        failure.rpc_code,
        failure.result_type,
        failure.google_status,
        failure.google_reason,
        failure.classification,
        int((time.monotonic() - started) * 1000),
    )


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

    Only a confirmed service-wide refusal is cached. ``fallback_on_transport_error=False`` keeps a transport failure,
    5xx, tool error or ambiguous error text from falling back to REST (for writes like send_message, where a retry
    could double-send)."""
    m = mode()
    if m == "off":
        raise McpFallback()
    if m == "auto" and _cached_fallback(service, identity):
        raise McpFallback()
    body = mcp_client.rpc("tools/call", {"name": tool, "arguments": args})
    started = time.monotonic()
    transport: Problem | None = None
    try:
        extra = (
            {"max_bytes": GMAIL_OPEN_HTTP_MAX_BYTES}
            if service == "gmail" and tool in ("get_message", "get_thread")
            else {}
        )
        response = mcp_call(endpoint, token=token, body=body, timeout=timeout, **extra)
    except _McpHttpError as http_err:
        failure = _http_failure(http_err)
    except Problem as problem:
        failure, transport = _Failure("unavailable"), problem
    else:
        failure = _classify(response, allow_text=fallback_on_transport_error)
        if failure is None:
            return _payload(response)
    _report(failure, service, tool, started)
    kind = failure.classification
    if kind == "service_disabled":
        _record_fallback(service, identity)
    # A transport failure or a tool error that names no policy, approval, missing item or quota is retried over REST
    # for this call only: one tool failing (get_message while list_labels works) leaves MCP on for the rest.
    if m == "auto" and (
        kind in ("service_disabled", "auth") or (kind in _CALL_FALLBACKS and fallback_on_transport_error)
    ):
        raise McpFallback()
    if transport is not None:
        raise transport
    raise _problem(failure, tool)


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
        fallback_on_transport_error=fallback_on_transport_error and tool != "send_message",
    )


def calendar(tool: str, args: Json, *, token: str, identity: str, timeout: float = TIMEOUT) -> Any:
    """Call a Calendar MCP tool."""
    return _tool_call(CALENDAR_MCP, tool, args, token=token, identity=identity, service="calendar", timeout=timeout)


# ---------------------------------------------------------------- probe


def probe(service: str, token: str) -> str:
    """``"enabled"``, ``"disabled"`` or ``"unknown"``: whether the MCP API is reachable. A transport failure is
    unknown, not disabled."""
    endpoint, tool = (GMAIL_MCP, "list_labels") if service == "gmail" else (CALENDAR_MCP, "list_calendars")
    try:
        _tool_call(
            endpoint, tool, {}, token=token, identity="_probe", service=service, fallback_on_transport_error=False
        )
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
