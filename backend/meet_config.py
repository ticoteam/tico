# pyright: strict
"""Tico Meet's settings from the environment (the meet profile: TICO_MEET_URL, TICO_MEET_INTERNAL_URL and its key).

Core reads them without Calls: the boot's Caddy configuration (backend/caddy_assets.py) routes /rtc to LiveKit's
signal before any module registers. Calls' media (backend/modules/channels/calls/call_media.py) reads the same."""

import os
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class MeetConfig:
    url: str  # what clients connect to (wss://...), from TICO_MEET_URL
    internal_url: str  # the server's address for LiveKit's server API, from TICO_MEET_INTERNAL_URL
    api_key: str
    api_secret: str


def config_from_env(environ: Mapping[str, object] | None = None) -> MeetConfig | None:
    """The Tico Meet settings, or None when the meet profile is not set up (every value must be present)."""
    environ = os.environ if environ is None else environ
    values = {
        name: str(environ.get(name, "")).strip()
        for name in ("TICO_MEET_URL", "TICO_MEET_INTERNAL_URL", "TICO_MEET_API_KEY", "TICO_MEET_API_SECRET")
    }
    if not all(values.values()):
        return None
    return MeetConfig(
        url=values["TICO_MEET_URL"].rstrip("/"),
        internal_url=values["TICO_MEET_INTERNAL_URL"].rstrip("/"),
        api_key=values["TICO_MEET_API_KEY"],
        api_secret=values["TICO_MEET_API_SECRET"],
    )
