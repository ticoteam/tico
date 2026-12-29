"""Plain values from a meeting tool's answer (Granola, Google Meet, Zoom), cleaned before they reach the hub.

Shared by the hub's Granola connection (backend/modules/channels/calls/granola_mcp.py) and the computer's
meeting importers (runner_support/importers/base.py).
"""

import re
from datetime import datetime, timezone


def moment(value, default=None):
    """An aware datetime from epoch seconds or milliseconds or an ISO 8601 string (UTC when it names no zone),
    else `default`."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return default
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return default
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def text(value, limit=500):
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def email_of(value):
    value = str(value or "").strip().lower()
    return value if re.fullmatch(r"[^@\s<>]{1,64}@[^@\s<>]{1,255}", value) else ""


def https_url(value):
    value = str(value or "").strip()
    return value if re.fullmatch(r"https://[^\s<>]{1,480}", value) else ""


def people(*entries):
    """Participants for the hub: unique, emails when known, at most 100."""
    out, seen = [], set()
    for entry in entries:
        name, email = entry if isinstance(entry, tuple) else ("", entry)
        email, name = email_of(email), text(name, 120)
        key = email or name.lower()
        if key and key not in seen:
            seen.add(key)
            out.append({"name": name, "email": email} if email and name else email or name)
    return out[:100]
