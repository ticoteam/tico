"""Social account setup, reporting, and posts through the outbound gate."""

import json
from urllib.parse import quote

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
    return _queue(api, args, "post", args["payload"])


def _queue(api, args, operation, payload):
    body = {
        "channel": "social",
        "operation": operation,
        "destination": args.get("destination", payload.get("account_id", "")),
        "occurrence_key": args["occurrence_key"],
        "payload": payload,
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


ACCOUNT = _s("Connected social account ID")
PAGE = {"limit": {**LIMIT, "maximum": 50}, "cursor": _s("Cursor returned by the previous page")}
INBOX = {**PAGE, "account_id": ACCOUNT, "platform": _s("Filter by social platform")}
POST = _s("ID of the social post")
COMMENT = _s("ID of the comment to answer")
REVIEW = _s("ID of the review to answer")
CONVERSATION = _s("ID of the direct message conversation")
REPLY = {
    "account_id": ACCOUNT,
    "message": _s("Text of the reply"),
    "occurrence_key": _s("Stable key for this reply, e.g. launch:comment-1"),
    "task": TASK_ID,
}


def _read(api, args, path, keys):
    return api.get("social/" + path, **{key: args[key] for key in keys if key in args})


@tool(
    "tico_social_comments",
    "List social posts with comments or read the comments on one post.",
    {**INBOX, "post_id": POST},
)
def social_comments(api, args):
    if post_id := args.get("post_id"):
        return _read(api, args, f"comments/{quote(post_id, safe='')}", (*PAGE, "account_id"))
    return _read(api, args, "comments", INBOX)


@tool("tico_social_reviews", "Read reviews on connected social accounts.", INBOX)
def social_reviews(api, args):
    return _read(api, args, "reviews", INBOX)


@tool(
    "tico_social_conversations",
    "List social direct message conversations or read the messages in one conversation.",
    {**INBOX, "conversation_id": CONVERSATION},
)
def social_conversations(api, args):
    if conversation_id := args.get("conversation_id"):
        return _read(api, args, f"conversations/{quote(conversation_id, safe='')}/messages", (*PAGE, "account_id"))
    return _read(api, args, "conversations", INBOX)


@tool("tico_social_mentions", "Read mentions of connected social accounts.", INBOX)
def social_mentions(api, args):
    return _read(api, args, "mentions", INBOX)


def _queue_reply(api, args, operation, *ids):
    return _queue(
        api, args, operation, {field: args[field] for field in ("account_id", "message", *ids) if field in args}
    )


@tool(
    "tico_social_reply_comment",
    "Queue a reply on a social post or to a specific comment through the outbound gate.",
    {**REPLY, "post_id": POST, "comment_id": COMMENT},
    required=("account_id", "message", "occurrence_key", "post_id"),
    writes=True,
)
def social_reply_comment(api, args):
    return _queue_reply(api, args, "reply_comment", "post_id", "comment_id")


@tool(
    "tico_social_reply_review",
    "Queue a social review reply through the outbound gate.",
    {**REPLY, "review_id": REVIEW},
    required=("account_id", "message", "occurrence_key", "review_id"),
    writes=True,
)
def social_reply_review(api, args):
    return _queue_reply(api, args, "reply_review", "review_id")


@tool(
    "tico_social_reply_dm",
    "Queue a reply to a social direct message through the outbound gate.",
    {**REPLY, "conversation_id": CONVERSATION},
    required=("account_id", "message", "occurrence_key", "conversation_id"),
    writes=True,
)
def social_reply_dm(api, args):
    return _queue_reply(api, args, "reply_dm", "conversation_id")


@tool("tico_social_queue_slots", "Read the recurring weekly Social posting schedule and its next slots.", {})
def social_queue_slots(api, args):
    return api.get("social/queue/slots")


CLI = (
    Group("social", "connected social accounts, posts, inbox and analytics"),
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
    Command("social comments", "list social posts with comments", example="tico social comments --platform linkedin"),
    Command("social reviews", "read reviews", example="tico social reviews --platform googlebusiness"),
    Command(
        "social conversations", "read direct message conversations", example="tico social conversations --limit 10"
    ),
    Command("social mentions", "read mentions", example="tico social mentions"),
    Command(
        "social reply-comment",
        "queue a comment reply",
        args=(
            Arg("account_id", "--account-id"),
            Arg("post_id", "--post-id"),
            Arg("message", "--message"),
            Arg("occurrence_key", "--key"),
        ),
        example="tico social reply-comment --account-id acct-1 --post-id post-1 --key launch:comment-1 --message 'Thanks!'",
    ),
    Command(
        "social reply-review",
        "queue a review reply",
        args=(
            Arg("account_id", "--account-id"),
            Arg("review_id", "--review-id"),
            Arg("message", "--message"),
            Arg("occurrence_key", "--key"),
        ),
        example="tico social reply-review --account-id acct-1 --review-id rev-1 --key launch:review-1 --message 'Thanks!'",
    ),
    Command(
        "social reply-dm",
        "queue a direct message reply",
        args=(
            Arg("account_id", "--account-id"),
            Arg("conversation_id", "--conversation-id"),
            Arg("message", "--message"),
            Arg("occurrence_key", "--key"),
        ),
        example="tico social reply-dm --account-id acct-1 --conversation-id conv-1 --key launch:dm-1 --message 'Thanks!'",
    ),
    Command("social queue-slots", "read the recurring posting schedule", example="tico social queue-slots"),
)
