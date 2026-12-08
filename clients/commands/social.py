"""Social account setup, reporting, and posts through the outbound gate."""

import json

from clients.cli_spec import Arg, Command, Group
from clients.commands._registry import tool
from clients.commands._schemas import TASK_ID, _key, _s

LIMIT = {"type": "integer", "minimum": 1, "maximum": 100, "description": "Maximum results (default 50)"}


@tool("tico_social_status", "Social setup status and connected account count.", {})
def social_status(api, args):
    return api.get("social/status")


@tool("tico_social_accounts", "Connected social accounts, including their IDs, platforms and connection status.", {})
def social_accounts(api, args):
    return api.get("social/accounts")


@tool(
    "tico_social_connect",
    "Create the Tico sign-in link for a social platform. An owner or admin opens the link to connect the account.",
    {"platform": _s("Social platform, e.g. twitter"), "redirect_url": _s("Return URL on this Tico install")},
    required=("platform",),
    writes=True,
)
def social_connect(api, args):
    body = {field: args[field] for field in ("platform", "redirect_url") if field in args}
    return api.post("social/connect", body, key=_key(args))


@tool(
    "tico_social_post",
    "Queue a social post through the outbound gate. Check its state for approval or policy blocks. "
    "Reuse the same occurrence key to look up the same action on retry.",
    {
        "destination": _s(
            "Platform and account ID, e.g. twitter:acct-1. For multiple accounts, give platforms in payload."
        ),
        "occurrence_key": _s("Stable key for this post, e.g. launch:announcement"),
        "payload": {
            "type": "object",
            "description": "Post content and optional scheduling, media, thread items or platform settings. "
            "With platforms omitted, the post goes to the single account in destination.",
            "properties": {
                "content": _s("Post text, optional for media-only posts and X threads"),
                "platforms": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"platform": _s("Platform"), "account_id": _s("Connected account ID")},
                        "required": ["platform", "account_id"],
                    },
                },
                "publish_now": {"type": "boolean"},
                "scheduled_for": _s("ISO timestamp for scheduled publication"),
                "timezone": _s("Time zone, e.g. America/Los_Angeles"),
                "media_items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"type": _s("Media type", enum=["image", "video"]), "url": _s("HTTPS media URL")},
                        "required": ["type", "url"],
                        "additionalProperties": False,
                    },
                },
                "platform_specific_data": {"type": "object"},
                "title": _s("Post title"),
            },
        },
        "task": TASK_ID,
    },
    required=("destination", "occurrence_key", "payload"),
    writes=True,
)
def social_post(api, args):
    body = {
        "channel": "social",
        "operation": "post",
        **{field: args[field] for field in ("destination", "occurrence_key", "payload")},
    }
    if args.get("task"):
        body["task_id"] = args["task"]
    return api.post("outbound-actions", body, key=_key(args))


@tool(
    "tico_social_posts",
    "List recent and scheduled social posts.",
    {"status": _s("Filter by post status"), "limit": {**LIMIT, "maximum": 50}},
)
def social_posts(api, args):
    return api.get("social/posts", **{field: args[field] for field in ("status", "limit") if field in args})


@tool(
    "tico_social_analytics",
    "Read social analytics for connected accounts.",
    {
        "platform": _s("Filter by social platform"),
        "from_date": _s("Start date, YYYY-MM-DD"),
        "to_date": _s("End date, YYYY-MM-DD"),
        "limit": LIMIT,
    },
)
def social_analytics(api, args):
    return api.get(
        "social/analytics",
        **{field: args[field] for field in ("platform", "from_date", "to_date", "limit") if field in args},
    )


CLI = (
    Group("social", "connected social accounts, outbound posts and analytics"),
    Command("social status", "Social setup status", example="tico social status"),
    Command("social accounts", "list connected accounts", example="tico social accounts"),
    Command("social connect", "create an account sign-in link", example="tico social connect twitter"),
    Command(
        "social post",
        "queue a social post for publication",
        args=(
            Arg("destination", "--to"),
            Arg("occurrence_key", "--key"),
            Arg("payload", "--payload", type=json.loads, metavar="JSON"),
        ),
        example='tico social post --to twitter:acct-1 --key launch:announcement --payload \'{"content":"We are live!"}\'',
    ),
    Command("social posts", "list recent and scheduled posts", example="tico social posts --status scheduled"),
    Command("social analytics", "read social analytics", example="tico social analytics --platform twitter"),
)
