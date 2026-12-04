# pyright: strict
"""The answers of the Updates routes (backend/openapi_v2.py gathers them)."""

from ..api_contract import ref
from ._base import SCHEMAS, items, obj

SCHEMAS.update(
    {
        # An update as the list and its page read it (backend/updates.py): a bot's, or a person's own.
        "UpdateView": obj(
            {
                "id": "s",
                "bot": {"type": "string", "description": "An agent's slug, or human:<id>"},
                "kind": "s",
                "day": "s",
                "headline": "s",
                "body": "s",
                "slides": {"type": ["object", "null"]},
                "replies": "i",
                "read": "b",
                "archived": "b",
                "created_at": "s",
                "updated_at": "s",
            },
            required=["id", "bot", "kind", "created_at"],
        ),
        "UpdateList": obj(
            {"updates": items(ref("UpdateView")), "unread": "i", "next_before": "n"},
            required=["updates", "unread"],
            cadence={
                "type": "object",
                "description": "With cadence=true: {bot: {every_days, may_edit}} for every bot whose updates the caller reads",
                "additionalProperties": obj({"every_days": "i", "may_edit": "b"}, required=["every_days", "may_edit"]),
            },
        ),
        # A bot's update settings (backend/updates.py settings): every_days is its cadence; daily and weekly are
        # retired, kept for a rollback.
        "BotUpdateSettings": obj(
            {"bot": "s", "daily": "b", "weekly": "b", "every_days": "i"},
            required=["bot", "daily", "weekly", "every_days"],
        ),
        "UpdateDetail": obj({"update": ref("UpdateView"), "thread": "a"}),
        "UpdatesMarked": obj({"marked": "i", "read": "b"}),
        "UpdateArchiveResult": obj(
            {"updated": "i", "archived": "b", "unread": "i"}, required=["updated", "archived", "unread"]
        ),
        "Unread": obj(
            {"unread": "i"},
            meetings_pending={
                "type": "integer",
                "description": "Pending meetings filed for the caller; never part of Needs you",
            },
        ),
    }
)
