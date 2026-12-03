# pyright: strict
"""Pure email helpers the server keeps from the retired computer-side mail CLI (connectors/mail).

Nothing here talks to Google: MIME in and out (compose), the deterministic lint, the hub label names, the Gmail message
normalizer and attachment decoding (gmail), and the meeting link of a calendar event (calendar). This module holds the
time zone they share and re-exports their errors, which live in Core (backend/channel_hooks.py).
"""

from datetime import tzinfo
from zoneinfo import ZoneInfo

from backend.channel_hooks import Failure, Refused  # Core raises and catches them too

__all__ = ["DEFAULT_TZ", "INTERNAL_DOMAIN", "MAX_BODY", "TRUNCATED", "Failure", "Refused", "zone"]

DEFAULT_TZ = "America/Los_Angeles"
MAX_BODY = 32 * 1024  # characters, per docs/mail-service.md
TRUNCATED = "\n\n[... truncated at %d characters ...]" % MAX_BODY
INTERNAL_DOMAIN = "acme.example"


def zone(name: str | None = DEFAULT_TZ) -> tzinfo:
    try:
        return ZoneInfo(name or DEFAULT_TZ)
    except Exception as e:
        raise Failure(f"unknown timezone {name!r}", "Use an IANA name like America/Los_Angeles.") from e
