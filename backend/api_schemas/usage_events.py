# pyright: strict
"""The answers of the Usage events routes (backend/usage_events.py; backend/openapi_v2.py gathers them)."""

from ._base import SCHEMAS, obj

SCHEMAS.update(
    {
        "UsageEventRecorded": obj(
            {
                "id": "s",
                "name": {"type": "string", "description": "The event, from the allow-list"},
                "surface": {"type": "string", "enum": ["web", "desktop"], "description": "Where it happened"},
                "created_at": "s",
            }
        ),
    }
)
