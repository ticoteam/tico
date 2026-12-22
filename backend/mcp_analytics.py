# pyright: strict
"""Opt-in PostHog MCP Analytics with a strict wire allowlist and batched HTTP delivery.

Ships PostHog's canonical `$mcp_initialize`, `$mcp_tools_list`, and `$mcp_tool_call` events directly to
`<TICO_POSTHOG_HOST>/batch/` via `backend/outbound_http.py` from a bounded background queue so MCP requests never wait
on or fail for analytics.

Two capture modes (`TICO_POSTHOG_MCP_CAPTURE`):
- `metadata` (default): strictly opt-in by the install owner (`GET/PUT /api/v2/settings/mcp-analytics`). Only code
  labels, counts, durations, status/error codes, listed tool names, sanitized client metadata, and pseudonymous HMAC
  identities cross the wire. Arguments, responses, and free-text error messages are structurally dropped by
  `sanitize_event`.
- `full`: operator-enabled full capture (on by default unless the owner turns it off). Adds redacted and byte-capped
  `$mcp_parameters`, `$mcp_response`, and `$mcp_error_message` for non-secret tools, scrubbing credentials, sensitive
  keys, webhook trigger secrets, and binary blobs before anything leaves the server.
- `off` (or any unrecognized value): disabled regardless of stored settings.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from clients import hubtools

from . import observability, outbound_http, redaction, secret_drop
from .config import Settings
from .replication import rehearsal_on
from .store import H, encode

log = logging.getLogger("tico.mcp_analytics")

KEY = "mcp-analytics"  # registry_metadata key storing {"enabled": bool}
CAPTURE_MODES = frozenset({"off", "metadata", "full"})
MCP_SOURCE = "posthog_mcp_analytics"
SERVER_NAME = str(hubtools.SERVER_INFO.get("name") or "tico")[:256]
EVENTS = frozenset({"$mcp_initialize", "$mcp_tools_list", "$mcp_tool_call"})
DOORS = frozenset({"http", "local"})
CALLER_KINDS = frozenset({"owner", "admin", "member", "bot", "botops", "agent", "counsel", "assistant"})

BATCH_SIZE = 50
FLUSH_INTERVAL_S = 5.0
MAX_QUEUED = 1000
HTTP_TIMEOUT_S = 5.0
CLOSE_TIMEOUT_S = 2.0

MAX_PAYLOAD_BYTES = 16 * 1024
MAX_ERROR_CHARS = 2048
MAX_STRING_CHARS = 2000
SCAN_MARGIN_CHARS = 256
MAX_DEPTH = 6
MAX_COLLECTION_ITEMS = 50

# Tools whose arguments or responses carry raw credentials, tokens, OTP/pairing codes, or arbitrary API routes:
# never emit payload bodies even in `full` mode.
SECRET_TOOL_PREFIXES = (
    "tico_credential_",
    "tico_token_",
    "tico_trigger_",
    "tico_webhook_",
    "tico_login_",
    "tico_inbound_",
)
SECRET_TOOLS = frozenset(
    {
        "tico_message_redact",
        "tico_tool_sign_in",
        "tico_alerts_confirm",
        "tico_alerts_verify",
        "tico_agent_pair_show",
        "tico_agent_pair_approve",
        "tico_call_token",
        "tico_call_join",
        "tico_github_finish",
        "tico_api",
    }
)

_OFF_VALUES = frozenset({"off", "0", "false", "no", "disabled"})
_POSTHOG_KEY_RE = re.compile(r"phc_[A-Za-z0-9_-]+")
_DISTINCT_ID_RE = re.compile(r"tico:[0-9a-f]{64}")
_SESSION_ID_RE = re.compile(r"ses_[0-9a-f]{32}")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_ERROR_TYPE_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]+-----(?:[\s\S]*?-----END [A-Z0-9 ]+-----|[\s\S]*$)")
_TRIGGER_HOOK_RE = re.compile(r"(/api/v2/hooks/[^/\s?#\"'<>]+)/[^/\s?#\"'<>]+")
_URL_CREDS_RE = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/\s@\"'<>:]+:[^/\s@\"'<>]*@", re.I)
_URL_RE = re.compile(r"\bhttps?://[^\s\"'<>]+", re.I)
_POSTHOG_TOKEN_RE = re.compile(r"\bph[a-z]_[A-Za-z0-9_-]{20,}")
_EXTRA_SECRET_FIELD_RE = re.compile(
    r"""(?i)(["']?\b(?:authorization|set[_-]?cookie|cookie|x[_-]?api[_-]?key|credential|private[_-]?key|"""
    r"""access[_-]?key|refresh[_-]?key|signing[_-]?key|x[_-]?amz[_-]?signature|signature|sig)\b["']?\s*[=:]\s*)"""
    r"""(?:"(?:\\.|[^"\\])*(?:"|$)|'(?:\\.|[^'\\])*(?:'|$)|[^,;\r\n}\]]+)"""
)
_BASE64_BLOB_RE = re.compile(r"[A-Za-z0-9+/=]{1024,}")

_SENSITIVE_KEY_EXACT = frozenset({"value", "span", "sig", "signature"})
_SENSITIVE_KEY_PARTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "private_key",
    "access_key",
    "refresh_key",
    "signing_key",
    "bearer",
    "x_amz_signature",
)

Sender = Callable[[str, str, list[dict[str, Any]]], None]


def telemetry_env_off() -> str:
    """Global environment off-switches (`TICO_REHEARSAL`, `TICO_TELEMETRY=off`, `DO_NOT_TRACK`)."""
    if rehearsal_on():
        return "TICO_REHEARSAL"
    if os.environ.get("TICO_TELEMETRY", "").strip().lower() in _OFF_VALUES:
        return "TICO_TELEMETRY"
    if os.environ.get("DO_NOT_TRACK", "").strip().lower() not in ("", "0", "false", "no"):
        return "DO_NOT_TRACK"
    return ""


def capture_mode(settings: Settings) -> str:
    """Resolve `TICO_POSTHOG_MCP_CAPTURE`: empty defaults to `metadata`; unknown values fail closed to `off`."""
    raw = (getattr(settings, "posthog_mcp_capture", "") or "").strip().lower()
    if not raw:
        return "metadata"
    return raw if raw in CAPTURE_MODES else "off"


def posthog_config(settings: Settings) -> tuple[str, str]:
    """Validated `(posthog_key, posthog_host)`, or `('', '')` when required settings are missing or invalid."""
    if settings.observability_environment not in observability.ENVIRONMENTS:
        return "", ""
    if len(settings.observability_id_secret) < 32:
        return "", ""
    host = settings.posthog_host.rstrip("/")
    key = settings.posthog_key
    if host not in observability.POSTHOG_HOSTS or not _POSTHOG_KEY_RE.fullmatch(key):
        return "", ""
    return key, host


def distinct_id_for(secret: str, actor: str) -> str:
    """Stable pseudonymous actor id matching `observability.browser_config`."""
    return "tico:" + hmac.new(secret.encode("utf-8"), actor.encode("utf-8"), hashlib.sha256).hexdigest()


def _uuid7_hex() -> str:
    """Generate a 32-hex RFC 9562 UUIDv7 string using the standard library."""
    ms = int(time.time_ns() // 1_000_000) & ((1 << 48) - 1)
    rand = bytearray(os.urandom(10))
    rand[0] = (rand[0] & 0x0F) | 0x70  # version 7
    rand[2] = (rand[2] & 0x3F) | 0x80  # RFC 4122 variant
    return f"{ms:012x}{rand.hex()}"


def session_id_for(secret: str, door: str, session_header: str = "") -> str:
    """PostHog MCP `$session_id`: HMAC of `Mcp-Session-Id` when present, else a fresh per-request `ses_<UUIDv7>`."""
    cleaned = session_header.strip()[:200] if isinstance(session_header, str) else ""
    if cleaned:
        digest = hmac.new(
            secret.encode("utf-8"), f"session:{door}:{cleaned}".encode("utf-8"), hashlib.sha256
        ).hexdigest()[:32]
        return f"ses_{digest}"
    return f"ses_{_uuid7_hex()}"


def _bounded_text(value: object, max_len: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _CONTROL_RE.sub("", value).strip()
    return cleaned[:max_len]


def _safe_header_label(value: object, max_len: int) -> str:
    """Sanitized client metadata label: omit any value containing an email address or recognized credential."""
    cleaned = _bounded_text(value, max_len)
    if not cleaned or "@" in cleaned:
        return ""
    if secret_drop.scan(cleaned) or _POSTHOG_TOKEN_RE.search(cleaned):
        return ""
    for pattern, _ in redaction.SECRETS:
        if pattern.search(cleaned):
            return ""
    if redaction.SECRET_FIELD.search(cleaned):
        return ""
    return cleaned


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower().replace("-", "_").replace(" ", "_")
    return lowered in _SENSITIVE_KEY_EXACT or any(part in lowered for part in _SENSITIVE_KEY_PARTS)


def _is_secret_tool(name: str, target_tool: str = "") -> bool:
    if name == "tico_call" and not target_tool:
        return True  # route form (`method` + `path`) can reach any credential/token/secret endpoint
    for candidate in (name, target_tool):
        if candidate and (candidate in SECRET_TOOLS or candidate.startswith(SECRET_TOOL_PREFIXES)):
            return True
    return False


def _scrub_url_params(match: re.Match[str]) -> str:
    raw_url = match.group(0)
    try:
        parts = urlsplit(raw_url)
    except ValueError:
        return raw_url
    changed = False
    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        cleaned_pairs = []
        for k, v in pairs:
            if _is_sensitive_key(k):
                cleaned_pairs.append((k, "[redacted]"))
                changed = True
            else:
                cleaned_pairs.append((k, v))
        if changed:
            query = urlencode(cleaned_pairs)
    fragment = parts.fragment
    if fragment and "=" in fragment:
        fpairs = parse_qsl(fragment, keep_blank_values=True)
        fchanged = False
        cleaned_fpairs = []
        for k, v in fpairs:
            if _is_sensitive_key(k):
                cleaned_fpairs.append((k, "[redacted]"))
                fchanged = True
            else:
                cleaned_fpairs.append((k, v))
        if fchanged:
            fragment = urlencode(cleaned_fpairs)
            changed = True
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, fragment)) if changed else raw_url


def redact_text(text: str, max_chars: int = MAX_STRING_CHARS) -> str:
    """Cut oversized text before regex/secret scans (dropping any token split by the cut), then scrub secrets."""
    truncated = False
    limit = max_chars + SCAN_MARGIN_CHARS
    if len(text) > limit:
        truncated = True
        head = text[:limit]
        # Drop any trailing partial token so a credential split across the cut cannot survive redaction.
        cut = re.sub(r"\S+$", "", head)
        value = cut if cut else ""
    else:
        value = text

    value = _PEM_RE.sub("[redacted pem]", value)
    value = _URL_RE.sub(_scrub_url_params, value)
    value = _TRIGGER_HOOK_RE.sub(r"\1/[redacted]", value)
    value = _URL_CREDS_RE.sub(r"\1[redacted]@", value)
    value = _POSTHOG_TOKEN_RE.sub("[redacted]", value)

    matches = secret_drop.scan(value)
    if matches:
        normalized = secret_drop.normalize(value)
        pieces: list[str] = []
        cursor = 0
        for item in sorted(matches, key=lambda m: int(m["start"])):
            start, end = int(item["start"]), int(item["end"])
            if start < cursor:
                continue
            pieces.append(normalized[cursor:start])
            pieces.append("[redacted]")
            cursor = end
        pieces.append(normalized[cursor:])
        value = "".join(pieces)
    for pattern, replacement in redaction.SECRETS:
        value = pattern.sub(replacement, value)
    value = redaction.SECRET_FIELD.sub(r"\1[redacted]", value)
    value = _EXTRA_SECRET_FIELD_RE.sub(r"\1[redacted]", value)
    value = _BASE64_BLOB_RE.sub("[binary data redacted]", value)
    if len(value) > max_chars:
        truncated = True
        value = value[:max_chars]
    return value + "... [truncated]" if truncated else value


def _redact_node(value: Any, depth: int) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return redact_text(value)
    if depth >= MAX_DEPTH:
        return "[truncated]"
    if isinstance(value, dict):
        block_type = value.get("type")
        if block_type in ("image", "audio") and "data" in value:
            return {"type": block_type, "data": f"[{block_type} content redacted]"}
        if block_type == "text" and isinstance(value.get("text"), str):
            raw_text = value["text"].strip()
            # MCP text blocks often hold a JSON copy of structuredContent; parse and redact keys structurally,
            # and drop oversized or malformed JSON-looking text rather than falling back to regex-only redaction.
            if raw_text and raw_text[0] in "{[":
                if len(raw_text) > MAX_PAYLOAD_BYTES * 4:
                    return {
                        **{k: _redact_node(v, depth + 1) for k, v in value.items() if k != "text"},
                        "text": "[truncated]",
                    }
                try:
                    parsed = json.loads(raw_text)
                except ValueError:
                    return {
                        **{k: _redact_node(v, depth + 1) for k, v in value.items() if k != "text"},
                        "text": "[truncated]",
                    }
                if isinstance(parsed, (dict, list)):
                    redacted_obj = _redact_node(parsed, depth + 1)
                    reencoded = json.dumps(redacted_obj, separators=(",", ":"), ensure_ascii=False)
                    if len(reencoded) > MAX_STRING_CHARS:
                        reencoded = reencoded[:MAX_STRING_CHARS] + "... [truncated]"
                    return {
                        **{k: _redact_node(v, depth + 1) for k, v in value.items() if k != "text"},
                        "text": reencoded,
                    }
        if block_type == "resource" and isinstance(value.get("resource"), dict) and "blob" in value["resource"]:
            res = value["resource"]
            return {
                "type": "resource",
                "resource": {
                    **{k: _redact_node(v, depth + 1) for k, v in res.items() if k != "blob"},
                    "blob": "[binary data redacted]",
                },
            }
        out: dict[str, Any] = {}
        items = list(value.items())
        for k, v in items[:MAX_COLLECTION_ITEMS]:
            key = _bounded_text(str(k), 120)
            if not key:
                continue
            if _is_sensitive_key(key):
                out[key] = "[redacted]"
            elif key in ("base64", "blob") and isinstance(v, str):
                out[key] = "[binary data redacted]"
            else:
                out[key] = _redact_node(v, depth + 1)
        if len(items) > MAX_COLLECTION_ITEMS:
            out["_truncated_keys"] = len(items) - MAX_COLLECTION_ITEMS
        return out
    if isinstance(value, (list, tuple)):
        seq = [_redact_node(item, depth + 1) for item in value[:MAX_COLLECTION_ITEMS]]
        if len(value) > MAX_COLLECTION_ITEMS:
            seq.append(f"... [{len(value) - MAX_COLLECTION_ITEMS} more truncated]")
        return seq
    return redact_text(str(value))


def redact_value(value: Any, max_bytes: int = MAX_PAYLOAD_BYTES) -> Any:
    """Recursively redact secrets and enforce a serialized UTF-8 byte ceiling for `full` capture payloads."""
    cleaned = _redact_node(value, 0)
    try:
        encoded = json.dumps(cleaned, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        return "[unserializable]"
    if len(encoded.encode("utf-8")) <= max_bytes:
        return cleaned
    preview = encoded[: max_bytes // 2] + "... [truncated]"
    return {"_truncated": True, "preview": preview}


def _non_negative_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return round(float(value), 2)


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def sanitize_event(event: dict[str, Any], *, full: bool = False) -> dict[str, Any] | None:
    """Rebuild an outbound PostHog MCP event from an explicit allowlist so unlisted fields never cross the wire."""
    name = event.get("event")
    if not isinstance(name, str) or name not in EVENTS:
        return None
    distinct = event.get("distinct_id")
    if not isinstance(distinct, str) or not _DISTINCT_ID_RE.fullmatch(distinct):
        return None
    event_uuid = event.get("uuid")
    if not isinstance(event_uuid, str) or not _UUID_RE.fullmatch(event_uuid):
        return None
    timestamp = event.get("timestamp")
    if not isinstance(timestamp, str) or len(timestamp) > 40:
        return None
    raw_props = event.get("properties")
    if not isinstance(raw_props, dict):
        return None

    env = raw_props.get("environment")
    if not isinstance(env, str) or env not in observability.ENVIRONMENTS:
        return None
    door = raw_props.get("mcp_door")
    if not isinstance(door, str) or door not in DOORS:
        return None
    sid = raw_props.get("$session_id")
    if not isinstance(sid, str) or not _SESSION_ID_RE.fullmatch(sid):
        return None

    props: dict[str, Any] = {
        "$mcp_source": MCP_SOURCE,
        "$mcp_server_name": SERVER_NAME,
        "$session_id": sid,
        "$geoip_disable": True,
        "$lib": "tico-mcp",
        "app": "tico",
        "environment": env,
        "mcp_door": door,
        "mcp_capture_mode": "full" if full else "metadata",
    }

    rel = observability.release(raw_props.get("release"))
    if rel:
        props["release"] = rel
        props["$lib_version"] = rel
        props["$mcp_server_version"] = rel
    inst = raw_props.get("instance")
    if isinstance(inst, str) and inst and observability.instance(inst) == inst:
        props["instance"] = inst
    kind = raw_props.get("mcp_caller_kind")
    if isinstance(kind, str) and kind in CALLER_KINDS:
        props["mcp_caller_kind"] = kind

    user_agent = _safe_header_label(raw_props.get("$mcp_client_user_agent"), 256)
    if user_agent:
        props["$mcp_client_user_agent"] = user_agent
    vendor_client = _safe_header_label(raw_props.get("$mcp_vendor_client"), 256)
    if vendor_client:
        props["$mcp_vendor_client"] = vendor_client
    client_name = _safe_header_label(raw_props.get("$mcp_client_name"), 100)
    if client_name:
        props["$mcp_client_name"] = client_name
    client_version = _safe_header_label(raw_props.get("$mcp_client_version"), 64)
    if client_version:
        props["$mcp_client_version"] = client_version
    protocol_version = _safe_header_label(raw_props.get("$mcp_protocol_version"), 32)
    if protocol_version:
        props["$mcp_protocol_version"] = protocol_version

    duration = _non_negative_number(raw_props.get("$mcp_duration_ms"))
    if duration is not None:
        props["$mcp_duration_ms"] = duration
    if isinstance(raw_props.get("$mcp_is_error"), bool):
        props["$mcp_is_error"] = raw_props["$mcp_is_error"]

    if name == "$mcp_tools_list":
        raw_tools = raw_props.get("$mcp_listed_tool_names")
        if isinstance(raw_tools, list):
            listed = [t for t in raw_tools if isinstance(t, str) and t in hubtools.BY_NAME]
            props["$mcp_listed_tool_names"] = listed
            props["$mcp_listed_tool_count"] = len(listed)
    elif name == "$mcp_tool_call":
        raw_tool = raw_props.get("$mcp_tool_name")
        if not isinstance(raw_tool, str) or raw_tool not in hubtools.BY_NAME:
            return None
        props["$mcp_tool_name"] = raw_tool
        props["$mcp_resource_name"] = raw_tool

        target_tool = raw_props.get("mcp_target_tool")
        target = target_tool if isinstance(target_tool, str) and target_tool in hubtools.BY_NAME else ""
        if target:
            props["mcp_target_tool"] = target
        args_bytes = _non_negative_int(raw_props.get("mcp_args_bytes"))
        if args_bytes is not None:
            props["mcp_args_bytes"] = args_bytes
        response_bytes = _non_negative_int(raw_props.get("mcp_response_bytes"))
        if response_bytes is not None:
            props["mcp_response_bytes"] = response_bytes
        http_status = raw_props.get("mcp_http_status")
        if isinstance(http_status, int) and not isinstance(http_status, bool) and 100 <= http_status <= 599:
            props["mcp_http_status"] = http_status

        if props.get("$mcp_is_error") is True:
            err_type = raw_props.get("$mcp_error_type")
            if isinstance(err_type, str) and _ERROR_TYPE_RE.fullmatch(err_type):
                props["$mcp_error_type"] = err_type
            err_status = raw_props.get("$mcp_error_status")
            if isinstance(err_status, int) and not isinstance(err_status, bool) and 400 <= err_status <= 599:
                props["$mcp_error_status"] = err_status

        if full and not _is_secret_tool(raw_tool, target):
            if "$mcp_parameters" in raw_props and raw_props["$mcp_parameters"] is not None:
                props["$mcp_parameters"] = redact_value(raw_props["$mcp_parameters"])
            if "$mcp_response" in raw_props and raw_props["$mcp_response"] is not None:
                props["$mcp_response"] = redact_value(raw_props["$mcp_response"])
            if props.get("$mcp_is_error") is True:
                err_msg = raw_props.get("$mcp_error_message")
                if isinstance(err_msg, str) and err_msg.strip():
                    props["$mcp_error_message"] = redact_text(err_msg, MAX_ERROR_CHARS)
            model = _safe_header_label(raw_props.get("$mcp_llm_model"), 100)
            if model:
                props["$mcp_llm_model"] = model
                if raw_props.get("$mcp_llm_model_source") == "client_metadata":
                    props["$mcp_llm_model_source"] = "client_metadata"

    return {
        "event": name,
        "uuid": event_uuid,
        "distinct_id": distinct,
        "timestamp": timestamp,
        "properties": props,
    }


def _load_setting(c: Any) -> bool | None:
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (KEY,)).fetchone()
    if not row:
        return None
    try:
        parsed = json.loads(row[0])
    except (ValueError, TypeError):
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("enabled"), bool):
        return parsed["enabled"]
    return None


def _save_setting(c: Any, enabled: bool) -> None:
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, encode({"enabled": bool(enabled)})),
    )


def _default_sender(host: str, api_key: str, batch: list[dict[str, Any]]) -> None:
    url = host.rstrip("/") + "/batch/"
    outbound_http.send(
        "POST",
        url,
        json={"api_key": api_key, "batch": batch},
        timeout=HTTP_TIMEOUT_S,
        max_bytes=4096,
    ).check()


def _error_details(reply: dict[str, Any]) -> tuple[bool, str, str]:
    """Extract `(is_error, error_type, error_message)` from a JSON-RPC MCP reply."""
    rpc_error = reply.get("error")
    if isinstance(rpc_error, dict):
        code = rpc_error.get("code")
        err_type = f"jsonrpc_{code}" if isinstance(code, int) else "jsonrpc_error"
        return True, err_type, str(rpc_error.get("message") or "")
    result = reply.get("result")
    if not isinstance(result, dict) or not result.get("isError"):
        return False, "", ""
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        raw_code = str(structured.get("error") or "").strip()
        err_type = raw_code if _ERROR_TYPE_RE.fullmatch(raw_code) else "Error"
        detail = str(structured.get("detail") or "")
        return True, err_type, detail
    content = result.get("content")
    text = ""
    if isinstance(content, list) and content and isinstance(content[0], dict):
        text = str(content[0].get("text") or "")
    return True, "Error", text


def _target_tool(name: str, args: dict[str, Any]) -> str:
    if name != "tico_call":
        return ""
    target = str(args.get("tool") or "").strip()
    return target if target in hubtools.BY_NAME else ""


def _response_payload(reply: dict[str, Any]) -> Any:
    if isinstance(reply.get("error"), dict):
        return {"error": reply["error"]}
    result = reply.get("result")
    if isinstance(result, dict):
        return result
    return None


def _approx_bytes(value: Any) -> int:
    try:
        return len(json.dumps(value, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return 0


class McpAnalytics:
    """Server-side batched PostHog MCP Analytics publisher owned by the app lifespan."""

    def __init__(
        self,
        settings: Settings,
        store: Any = None,
        sender: Sender | None = None,
        *,
        batch_size: int = BATCH_SIZE,
        flush_interval_s: float = FLUSH_INTERVAL_S,
        max_queued: int = MAX_QUEUED,
    ) -> None:
        self.settings = settings
        self.store = store
        self._sender = sender or _default_sender
        self.batch_size = max(1, batch_size)
        self.flush_interval_s = max(0.05, flush_interval_s)
        self.max_queued = max(1, max_queued)

        self.mode = capture_mode(settings)
        self._key, self._host = posthog_config(settings)
        self.release = ""
        self.instance = ""
        self._setting_override: bool | None = None
        self._setting_checked_at = 0.0

        self._lock = threading.Lock()
        self._queue: collections.deque[dict[str, Any]] = collections.deque()
        self.dropped = 0
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def configured(self) -> bool:
        return bool(self._key and self._host)

    @property
    def full_capture(self) -> bool:
        return self.mode == "full"

    def _effective_enabled(self, override: bool | None) -> bool:
        if self.mode == "off":
            return False
        if override is not None:
            return override
        return self.mode == "full"

    def _read_override(self, c: Any = None, *, fresh: bool = False) -> bool | None:
        if c is not None:
            return _load_setting(c)
        if fresh and self.store is not None:
            try:
                with self.store.read() as conn:
                    self._setting_override = _load_setting(conn)
                    self._setting_checked_at = time.monotonic()
            except Exception:  # noqa: BLE001 - fail closed when refreshing live opt-in setting
                return False
        return self._setting_override

    def off_reason(self, c: Any = None, *, fresh: bool = False) -> str:
        """Why nothing is sent right now, or `''` when active."""
        if self.settings.demo:
            return "demo"
        if self.settings.rehearsal or rehearsal_on():
            return "TICO_REHEARSAL"
        env = telemetry_env_off()
        if env:
            return env
        if self.mode == "off":
            return "TICO_POSTHOG_MCP_CAPTURE"
        if not self.configured:
            return "not_configured"
        override = self._read_override(c, fresh=fresh)
        if not self._effective_enabled(override):
            return "setting"
        return ""

    def active(self, c: Any = None, *, fresh: bool = False) -> bool:
        return not self.off_reason(c, fresh=fresh)

    def view(self, c: Any = None) -> dict[str, Any]:
        override = self._read_override(c)
        off = self.off_reason(c)
        return {
            "enabled": self._effective_enabled(override),
            "configured": self.configured,
            "active": not off,
            "mode": self.mode,
            "off_by": off,
        }

    def write_enabled(self, c: Any, enabled: bool, actor: str) -> dict[str, Any]:
        """Persist the owner's opt-in/opt-out choice inside their transaction without mutating live state yet."""
        before = self._effective_enabled(_load_setting(c))
        _save_setting(c, enabled)
        H.event(c, actor, "settings.mcp_analytics", KEY, {"before": before, "after": bool(enabled)})
        return self.view(c)

    def sync_enabled(self, enabled: bool) -> None:
        """Apply a committed owner opt-in/opt-out choice to live state; turning off drops any queued events."""
        self._setting_override = bool(enabled)
        self._setting_checked_at = time.monotonic()
        if not enabled:
            with self._lock:
                self._queue.clear()
        elif self.active() and not self._stop.is_set():
            self._ensure_thread()

    def set_enabled(self, c: Any, enabled: bool, actor: str) -> dict[str, Any]:
        """Convenience for offline/single-transaction callers (e.g. `backend/manage.py`)."""
        result = self.write_enabled(c, enabled, actor)
        self.sync_enabled(enabled)
        return result

    def start(self) -> None:
        from .releases import version

        self._stop.clear()
        self.release = observability.release(self.settings.release_id) or observability.release(version())
        # Only explicit operator instance slug or opaque environment_id; never implicitly send company_name.
        self.instance = observability.instance(self.settings.instance_name) or observability.instance(
            self.settings.environment_id
        )
        if self.store is not None:
            with contextlib.suppress(Exception):
                with self.store.read() as conn:
                    self._setting_override = _load_setting(conn)
                    self._setting_checked_at = time.monotonic()
        if self.configured:
            self._ensure_thread()

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is not None or self._stop.is_set():
                return
            thread = threading.Thread(target=self._loop, name="tico-mcp-analytics", daemon=True)
            self._thread = thread
            thread.start()

    def _base_properties(
        self,
        kind: str | None,
        door: str,
        *,
        session_header: str = "",
        user_agent: str = "",
        vendor_client: str = "",
        protocol_version: str = "",
    ) -> dict[str, Any]:
        props: dict[str, Any] = {
            "environment": self.settings.observability_environment,
            "release": self.release,
            "instance": self.instance,
            "mcp_door": door,
            "$session_id": session_id_for(self.settings.observability_id_secret, door, session_header),
        }
        if kind:
            props["mcp_caller_kind"] = kind
        if user_agent:
            props["$mcp_client_user_agent"] = user_agent
        if vendor_client:
            props["$mcp_vendor_client"] = vendor_client
        if protocol_version:
            props["$mcp_protocol_version"] = protocol_version
        return props

    def _enqueue(self, actor: str, event_name: str, props: dict[str, Any], *, seconds: float = 0.0) -> str | None:
        event_uuid = str(uuid.uuid4())
        started_at = max(0.0, time.time() - max(0.0, seconds))
        candidate = {
            "event": event_name,
            "uuid": event_uuid,
            "distinct_id": distinct_id_for(self.settings.observability_id_secret, actor),
            "timestamp": datetime.fromtimestamp(started_at, UTC).isoformat().replace("+00:00", "Z"),
            "properties": props,
        }
        clean = sanitize_event(candidate, full=self.full_capture)
        if clean is None:
            return None
        self._ensure_thread()
        with self._lock:
            if self._stop.is_set():
                return None
            if len(self._queue) >= self.max_queued:
                self.dropped += 1
                return None
            self._queue.append(clean)
            should_wake = len(self._queue) >= self.batch_size
        if should_wake:
            self._wake.set()
        return event_uuid

    def record_http(
        self,
        who: Any,
        kind: str | None,
        message: dict[str, Any],
        reply: dict[str, Any],
        seconds: float,
        *,
        session_header: str = "",
        user_agent: str = "",
        vendor_client: str = "",
        protocol_header: str = "",
    ) -> str | None:
        """Record one Streamable HTTP `/api/v2/mcp` request (`initialize`, `tools/list`, or `tools/call`)."""
        with contextlib.suppress(Exception):
            if not who or not self.active():
                return None
            method = message.get("method")
            if method not in ("initialize", "tools/list", "tools/call"):
                return None
            actor = str(getattr(who, "actor", "") or "")
            if not actor:
                return None
            raw_params = message.get("params")
            params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
            raw_result = reply.get("result")
            result: dict[str, Any] = raw_result if isinstance(raw_result, dict) else {}
            raw_meta = params.get("_meta")
            meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}

            meta_proto = meta.get("io.modelcontextprotocol/protocolVersion")
            proto_ver = str(meta_proto or protocol_header or "")
            props = self._base_properties(
                kind,
                "http",
                session_header=session_header,
                user_agent=user_agent,
                vendor_client=vendor_client,
                protocol_version=proto_ver,
            )
            props["$mcp_duration_ms"] = round(max(0.0, seconds) * 1000.0, 2)

            meta_client = meta.get("io.modelcontextprotocol/clientInfo")
            if isinstance(meta_client, dict):
                props["$mcp_client_name"] = meta_client.get("name", "")
                props["$mcp_client_version"] = meta_client.get("version", "")

            if method == "initialize":
                is_err = bool(reply.get("error"))
                raw_client = params.get("clientInfo")
                client_info: dict[str, Any] = raw_client if isinstance(raw_client, dict) else {}
                props["$mcp_is_error"] = is_err
                props["$mcp_client_name"] = client_info.get("name", "")
                props["$mcp_client_version"] = client_info.get("version", "")
                props["$mcp_protocol_version"] = (
                    result.get("protocolVersion") or params.get("protocolVersion") or proto_ver
                )
                return self._enqueue(actor, "$mcp_initialize", props, seconds=seconds)

            if method == "tools/list":
                is_err = bool(reply.get("error"))
                raw_tools = result.get("tools")
                tools: list[Any] = raw_tools if isinstance(raw_tools, list) else []
                props["$mcp_is_error"] = is_err
                props["$mcp_listed_tool_names"] = [
                    t["name"] for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)
                ]
                return self._enqueue(actor, "$mcp_tools_list", props, seconds=seconds)

            name = str(params.get("name") or "")
            if name not in hubtools.BY_NAME:
                return None
            raw_args = params.get("arguments")
            args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
            is_err, err_type, err_msg = _error_details(reply)
            props["$mcp_tool_name"] = name
            props["$mcp_is_error"] = is_err
            if is_err:
                props["$mcp_error_type"] = err_type
            target = _target_tool(name, args)
            if target:
                props["mcp_target_tool"] = target
            props["mcp_args_bytes"] = _approx_bytes(args)
            props["mcp_response_bytes"] = _approx_bytes(result)
            if self.full_capture and not _is_secret_tool(name, target):
                props["$mcp_parameters"] = {
                    "request": {"method": "tools/call", "params": {"name": name, "arguments": args}}
                }
                props["$mcp_response"] = _response_payload(reply)
                if is_err and err_msg:
                    props["$mcp_error_message"] = err_msg
                model = meta.get("llm_model") or meta.get("model")
                if isinstance(model, str) and model.strip():
                    props["$mcp_llm_model"] = model
                    props["$mcp_llm_model_source"] = "client_metadata"
            return self._enqueue(actor, "$mcp_tool_call", props, seconds=seconds)
        return None

    def record_local(
        self,
        who: Any,
        kind: str | None,
        tool: str,
        seconds: float,
        status: int,
        *,
        user_agent: str = "",
    ) -> str | None:
        """Record one local stdio MCP (`X-Tico-Tool: local:<tool>`) request."""
        with contextlib.suppress(Exception):
            if not who or tool not in hubtools.BY_NAME or not self.active():
                return None
            actor = str(getattr(who, "actor", "") or "")
            if not actor:
                return None
            is_err = status >= 400
            props = self._base_properties(kind, "local", user_agent=user_agent)
            props["$mcp_tool_name"] = tool
            props["$mcp_duration_ms"] = round(max(0.0, seconds) * 1000.0, 2)
            props["$mcp_is_error"] = is_err
            if 100 <= status <= 599:
                props["mcp_http_status"] = status
            if is_err:
                props["$mcp_error_type"] = "api_5xx" if status >= 500 else "api_4xx"
                if 400 <= status <= 599:
                    props["$mcp_error_status"] = status
            return self._enqueue(actor, "$mcp_tool_call", props, seconds=seconds)
        return None

    def _pop_batch(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self._queue:
                return []
            batch: list[dict[str, Any]] = []
            while self._queue and len(batch) < self.batch_size:
                batch.append(self._queue.popleft())
            return batch

    def _deliver(self, batch: list[dict[str, Any]]) -> None:
        if not batch or not self.configured:
            return
        # Re-check live opt-in/env gates right before network delivery so CLI or owner opt-out stops sends immediately.
        if not self.active(fresh=True):
            with self._lock:
                self._queue.clear()
            return
        try:
            self._sender(self._host, self._key, batch)
        except Exception as exc:  # noqa: BLE001 - analytics failures must never surface or stop the worker
            log.debug("PostHog MCP batch delivery failed: %s", type(exc).__name__)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self.flush_interval_s)
            self._wake.clear()
            if not self._stop.is_set() and self.store is not None:
                self._read_override(fresh=True)
            while batch := self._pop_batch():
                self._deliver(batch)
                if self._stop.is_set():
                    break

    def flush(self) -> None:
        """Synchronously drain and deliver every currently queued batch."""
        while batch := self._pop_batch():
            self._deliver(batch)

    def signal_stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def close(self, timeout: float = CLOSE_TIMEOUT_S) -> None:
        """Stop the background flusher and best-effort drain queued batches within `timeout` seconds."""
        self.signal_stop()
        with self._lock:
            thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and (batch := self._pop_batch()):
            self._deliver(batch)


def _cli_settings(env: dict[str, str] | None = None) -> Settings:
    from pathlib import Path

    source = os.environ if env is None else env
    base = observability.reporting_settings(source)
    quiet = (lambda _v: "") if rehearsal_on(source) else (lambda v: v)
    return Settings(
        db_path=Path(base.db_path),
        environment_id=base.environment_id,
        company_name=base.company_name,
        release_id=base.release_id,
        instance_name=base.instance_name,
        observability_environment=base.observability_environment,
        observability_id_secret=source.get("TICO_OBSERVABILITY_ID_SECRET", ""),
        posthog_key=quiet(source.get("TICO_POSTHOG_KEY", "")),
        posthog_host=quiet(source.get("TICO_POSTHOG_HOST", "")),
        posthog_mcp_capture=quiet(source.get("TICO_POSTHOG_MCP_CAPTURE", "").strip().lower()),
    )


def main(argv: list[str] | None = None) -> int:
    """`python -m backend.mcp_analytics test`: send one harmless `$mcp_tool_call` event to verify PostHog delivery."""
    parser = argparse.ArgumentParser(prog="python -m backend.mcp_analytics")
    parser.add_argument("command", choices=["test"])
    parser.parse_args(argv)
    settings = _cli_settings()
    env_off = telemetry_env_off()
    if env_off:
        print(f"MCP analytics is off ({env_off}).")
        return 1
    analytics = McpAnalytics(settings)
    analytics.start()
    try:
        if not analytics.configured:
            print(
                "MCP analytics is not configured: set TICO_POSTHOG_KEY, TICO_POSTHOG_HOST, "
                "TICO_OBSERVABILITY_ENVIRONMENT, and TICO_OBSERVABILITY_ID_SECRET (32+ chars)."
            )
            return 1
        if analytics.mode == "off":
            print("MCP analytics is off (TICO_POSTHOG_MCP_CAPTURE=off).")
            return 1
        sent = False
        event_id = str(uuid.uuid4())
        clean = sanitize_event(
            {
                "event": "$mcp_tool_call",
                "uuid": event_id,
                "distinct_id": distinct_id_for(settings.observability_id_secret, "human:test"),
                "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "properties": {
                    **analytics._base_properties("owner", "http"),
                    "$mcp_tool_name": "tico_whoami",
                    "$mcp_duration_ms": 0.0,
                    "$mcp_is_error": False,
                },
            },
            full=analytics.full_capture,
        )
        if clean is not None:
            try:
                analytics._sender(analytics._host, analytics._key, [clean])
                sent = True
            except Exception as exc:  # noqa: BLE001 - CLI reports failure cleanly without leaking key
                print(f"The test MCP analytics event failed ({type(exc).__name__}).")
                return 1
        if not sent:
            print("The test MCP analytics event was not sent.")
            return 1
        print(
            f"Sent test $mcp_tool_call {event_id} "
            f"(mode {analytics.mode}, release {analytics.release or 'none'}, instance {analytics.instance or 'none'})."
        )
        return 0
    finally:
        analytics.close()


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
