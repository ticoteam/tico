# pyright: strict
"""The answers of the Updates routes (backend/openapi_v2.py gathers them)."""

from ..api_contract import ref
from ._base import SCHEMAS, items, obj

SCHEMAS.update(
    {
        # An update as the list and its page read it (backend/updates.py): a bot's.
        "UpdateView": obj(
            {
                "id": "s",
                "bot": {"type": "string", "description": "An agent's slug"},
                "kind": "s",
                "day": "s",
                "headline": "s",
                "body": "s",
                "slides": {"type": ["object", "null"]},
                "archived": "b",
                "created_at": "s",
                "updated_at": "s",
            },
            required=["id", "bot", "kind", "created_at"],
        ),
        "UpdateList": obj(
            {"updates": items(ref("UpdateView")), "next_before": "n"},
            required=["updates"],
            missed=items(obj({"bot": "s", "kind": "s", "day": "s", "reason": "n", "done_at": "n"})),
            cadence={
                "type": "object",
                "description": "With cadence=true: {bot: {every_hours, may_edit}} for every bot whose updates the caller "
                "reads; every_hours 0 is off",
                "additionalProperties": obj(
                    {"every_hours": "i", "may_edit": "b"}, required=["every_hours", "may_edit"]
                ),
            },
        ),
        # A bot's update cadence (backend/updates.py settings): every_hours, 0 for off.
        "BotUpdateSettings": obj({"bot": "s", "every_hours": "i"}, required=["bot", "every_hours"]),
        "UpdateDetail": obj({"update": ref("UpdateView")}, required=["update"]),
        "UpdateArchiveResult": obj({"updated": "i", "archived": "b"}, required=["updated", "archived"]),
    }
)
