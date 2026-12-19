# pyright: strict
"""The answers of the Session routes (backend/openapi_v2.py gathers them)."""

from ._base import SCHEMAS, items, obj

# One personal API token as its list shows it (backend/personal_tokens.py FIELDS): never the secret or its hash.
_TOKEN = obj(
    {
        "id": "s",
        "label": "s",
        "created_at": "s",
        "last_used_at": {"type": ["string", "null"], "description": "Null until the token is first used"},
        "expires_at": "n",
        "revoked_at": {"type": ["string", "null"], "description": "Null while the token works"},
    }
)

SCHEMAS.update(
    {
        "Me": obj(
            {
                "actor": "s",
                "role": "s",
                "email": "s",
                "slug": {"type": "string", "description": "A bot caller: its slug (a label; the actor holds its id)."},
                "tool_packs": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                    "description": "MCP tool packs for this caller ([] lists no tools), or null for the full listing.",
                },
            },
            required=["actor", "role", "email"],
        ),
        "Token": obj({"access_token": "s", "token_type": "s", "expires_in": "i", "idle_timeout": "i", "person": "s"}),
        "Revoked": obj({"revoked": "b"}),
        "PersonalTokenList": obj(
            {
                "tokens": items(_TOKEN) | {"description": "The caller's tokens, newest first, revoked ones included"},
                "can_create": {
                    "type": "boolean",
                    "description": "Whether this person may make a token (any person, unless the owner limits it to "
                    "admins); a token is only made from a browser sign-in",
                },
            }
        ),
        "PersonalTokenCreated": obj(
            {
                "id": "s",
                "token": {
                    "type": "string",
                    "description": "The token itself: shown in this answer only (a retry with the same "
                    "Idempotency-Key replays it); no read returns it",
                },
                "label": "s",
                "expires_at": "s",
            }
        ),
        "PersonalTokenRevoked": obj({"id": "s", "revoked": {"type": "boolean", "enum": [True]}}),
        "MyAssistantSettings": obj(
            {
                "ask_first": {
                    "type": "boolean",
                    "description": "When true, this person's own Assistant shows a Confirm card before acting",
                },
                "inbox_tidy": {
                    "type": "boolean",
                    "description": "When true (the default), this person's Assistant tidies their Inbox once a day",
                },
            },
            required=["ask_first", "inbox_tidy"],
        ),
    }
)
