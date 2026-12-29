# pyright: strict
"""The answers of the Triggers routes (backend/openapi_v2.py gathers them)."""

from ..api_contract import ref
from ._base import SCHEMAS, items, obj

SCHEMAS.update(
    {
        # A trigger as its list and its page read it (backend/triggers.py summary): the address never has its secret.
        "Trigger": obj(
            {
                "id": "s",
                "name": "s",
                "kind": "s",
                "event": "s",
                "url": {"type": "string", "description": "Its address without the secret; '' for a built-in one"},
                "builtin": "b",
                "created_by": "n",
                "created_at": "s",
                "last_received": "n",
                "received_24h": "i",
                "refused_24h": "i",
                "signed": "b",
                "preset": "s",
                "type_from": "s",
                "hourly": "i",
                "keep_days": "i",
                "unheard": "s",
                "automations": items(obj({"id": "s", "name": "s", "owner_id": "n"}, required=["id", "name"])),
            },
            required=["id", "name", "url", "builtin", "received_24h", "signed", "preset", "automations"],
        ),
        "TriggerList": obj({"triggers": items(ref("Trigger"))}),
        "TriggerSaved": obj({"trigger": ref("Trigger")}),
        # A write whose answer may carry a secret once (triggers.py `once`): a replay carries none and says so.
        "TriggerShownOnce": obj(
            {
                "trigger": obj(
                    {
                        "id": "s",
                        "event": "s",
                        "url": {"type": "string", "description": "The full address, secret included, this once"},
                        "signed": "b",
                        "preset": "s",
                        "signing_secret": {"type": "string", "description": "The signing secret, this once"},
                        "replayed": {"type": "boolean", "description": "A resend: no secret, ask for a new one"},
                    },
                    required=["id", "replayed"],
                )
            }
        ),
        "TriggerDeleted": obj({"trigger": obj({"id": "s", "deleted": "b"})}),
        "TriggerDeliveries": obj(
            {
                "deliveries": items(
                    obj(
                        {
                            "delivery": "s",
                            "received_at": "s",
                            "outcome": "s",
                            "reason": "n",
                            "type": "n",
                            "tasks": "i",
                            "rules": "i",
                            "stored": "b",
                        },
                        required=["delivery", "received_at", "outcome"],
                    )
                )
            }
        ),
        "TriggerDelivery": obj(
            {
                "delivery": obj(
                    {
                        "id": "s",
                        "received_at": "s",
                        "type": "n",
                        "bytes": "i",
                        "expired": "b",
                        "headers": {"type": "object", "additionalProperties": {"type": "string"}},
                        "body": "s",
                    },
                    required=["id", "received_at", "expired"],
                )
            }
        ),
    }
)
