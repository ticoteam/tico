"""Social account setup, reporting, and posts through the outbound gate."""

import json
import os
from urllib.parse import quote, urlsplit

from clients.cli_spec import Arg, Command, Group
from clients.commands._registry import tool
from clients.commands._schemas import TASK_ID, _key, _s
from clients.tico import STREAM_WAIT, APIError

LIMIT = {"type": "integer", "minimum": 1, "maximum": 100, "description": "Maximum results (default 50)"}
# The fields a new post and an edit of one share.
POST_FIELDS = {
    "platforms": {
        "type": "array",
        "description": "The accounts it goes to",
        "items": {
            "type": "object",
            "properties": {"platform": _s("Platform"), "account_id": _s("Connected account ID")},
            "required": ["platform", "account_id"],
        },
    },
    "scheduled_for": _s("ISO timestamp for scheduled publication"),
    "timezone": _s("Time zone, e.g. America/Los_Angeles"),
    "media_items": {
        "type": "array",
        "description": "Images and videos, each the type and url that tico_social_upload answers",
        "items": {
            "type": "object",
            "properties": {"type": _s("Media type", enum=["image", "video"]), "url": _s("HTTPS media URL")},
            "required": ["type", "url"],
            "additionalProperties": False,
        },
    },
    "platform_specific_data": {"type": "object", "description": "Platform settings, e.g. X threadItems"},
    "title": _s("Post title"),
}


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
    "Send a social post through the outbound gate: at once, at payload.scheduled_for, or in the next weekly slot with "
    "payload.queued. Check its state for approval or policy blocks. "
    "Reuse the same occurrence key to look up the same action on retry.",
    {
        "destination": _s(
            "Platform and account ID, e.g. twitter:acct-1. For multiple accounts, give platforms in payload."
        ),
        "occurrence_key": _s("Stable key for this post, e.g. launch:announcement"),
        "payload": {
            "type": "object",
            "description": "Post content and optional scheduling, media, thread items or platform settings. "
            "With platforms omitted, the post goes to the single account in destination. Give at most one of "
            "publish_now, scheduled_for and queued; with none, it publishes at once.",
            "additionalProperties": False,
            "properties": {
                "content": _s("Post text, optional for media-only posts and X threads"),
                "publish_now": {"type": "boolean", "description": "Publish at once"},
                "queued": {"type": "boolean", "description": "Publish in the next open weekly queue slot"},
                "queue_id": _s("With queued: which queue, when there is more than the default one"),
                **POST_FIELDS,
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
    "List social posts, the latest scheduled time first. For what goes out next, use status scheduled with sort "
    "scheduled-asc. When next_cursor is set there are more: pass it as cursor with the same filters.",
    {
        "status": _s("Filter by post status"),
        "from_date": _s("Only posts from this time: YYYY-MM-DD, or an ISO time with its offset"),
        "to_date": _s("Only posts up to this time: YYYY-MM-DD, or an ISO time with its offset"),
        "sort": _s("Order", enum=["scheduled-desc", "scheduled-asc", "created-desc", "created-asc"]),
        "cursor": _s("next_cursor from the page before"),
        "limit": {**LIMIT, "maximum": 50},
    },
)
def social_posts(api, args):
    fields = ("status", "from_date", "to_date", "sort", "cursor", "limit")
    return api.get("social/posts", **{field: args[field] for field in fields if field in args})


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


POST = _s("ID of the social post")


def _post_path(args):
    return "social/posts/" + quote(args["post_id"], safe="")


@tool(
    "tico_social_post_get",
    "Read one social post: its content, time, status and each account's result.",
    {"post_id": POST},
    required=("post_id",),
)
def social_post_get(api, args):
    return api.get(_post_path(args))


POST_CHANGES = {"content": _s("New post text"), **POST_FIELDS}


@tool(
    "tico_social_post_update",
    "Edit or reschedule a scheduled social post; fields left out stay as they are. For owners, admins, and bots the "
    "company lets post to Social on their own.",
    {"post_id": POST, **POST_CHANGES},
    required=("post_id",),
    writes=True,
)
def social_post_update(api, args):
    body = {field: args[field] for field in POST_CHANGES if field in args}
    return api.call("PUT", _post_path(args), body, key=_key(args))


@tool(
    "tico_social_post_delete",
    "Delete a scheduled social post before it goes out. For owners, admins, and bots the company lets post to Social "
    "on their own.",
    {"post_id": POST},
    required=("post_id",),
    writes=True,
)
def social_post_delete(api, args):
    return api.call("DELETE", _post_path(args), key=_key(args))


@tool(
    "tico_social_upload",
    "Upload an image or video from your checkout for a social post. Put the answer's type and url in the post's "
    "media_items.",
    {"path": _s("The image or video file, in your checkout")},
    required=("path",),
    writes=True,
    local=True,
)
def social_upload(api, args):
    from clients import bot_files as BF

    try:
        path, _ = BF.local_file(BF.checkout_root(), args["path"])
        name, content_type = BF.check_name(path.name)
        kind = content_type.partition("/")[0]
        with path.open("rb") as source:
            head = source.read(16)
            BF.check_program(name, head)
            if kind not in ("image", "video") or not BF.media_matches(name, head):
                raise BF.Refused(f"{name} is not an image or video")
            source.seek(0)
            size = os.fstat(source.fileno()).st_size
            made = api.post(
                "social/media/presign", {"filename": name, "content_type": content_type, "size": size}, key=_key(args)
            )
            _put_media(made["upload_url"], source, size, content_type)
    except BF.Refused as exc:
        raise APIError("bad_file", f"{exc}; upload an image or video from your checkout.", 422) from None
    return {"type": kind, "url": made["public_url"], "filename": name, "content_type": content_type, "size": size}


def _put_media(url, source, size, content_type):
    """Stream the file to its signed URL. The URL is the whole credential: Tico's token never goes to media storage, and
    the URL never goes into an error."""
    import http.client
    import urllib.error
    import urllib.request

    from clients.keepalive import NoRedirect

    if urlsplit(url).scheme != "https":
        raise APIError("upload_failed", "Tico Agent Tools did not return an HTTPS upload URL", 502)
    headers = {"Content-Type": content_type, "Content-Length": str(size)}
    request = urllib.request.Request(url, data=source, headers=headers, method="PUT")
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=STREAM_WAIT):
            pass
    except urllib.error.HTTPError as exc:
        with exc:
            raise APIError("upload_failed", f"Media storage refused the file ({exc.code})", 502) from None
    except (OSError, http.client.HTTPException):
        raise APIError("upload_failed", "The file did not reach media storage; try again", 502) from None


ACCOUNT = _s("Connected social account ID")
PAGE = {"limit": {**LIMIT, "maximum": 50}, "cursor": _s("Cursor returned by the previous page")}
INBOX = {**PAGE, "account_id": ACCOUNT, "platform": _s("Filter by social platform")}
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


HAS_REPLY = _s("Only reviews with a reply (true) or without one (false)", enum=["true", "false"])


@tool("tico_social_reviews", "Read reviews on connected social accounts.", {**INBOX, "has_reply": HAS_REPLY})
def social_reviews(api, args):
    return _read(api, args, "reviews", (*INBOX, "has_reply"))


@tool(
    "tico_social_conversations",
    "List social direct message conversations or read the messages in one conversation.",
    {
        **INBOX,
        "conversation_id": CONVERSATION,
        "status": _s("Filter the conversations", enum=["active", "archived"]),
    },
)
def social_conversations(api, args):
    if conversation_id := args.get("conversation_id"):
        return _read(api, args, f"conversations/{quote(conversation_id, safe='')}/messages", (*PAGE, "account_id"))
    return _read(api, args, "conversations", (*INBOX, "status"))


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


QUEUE = {
    "timezone": _s("Time zone of the slots, e.g. America/Los_Angeles"),
    "slots": {
        "type": "array",
        "maxItems": 70,
        "description": "Every weekly slot, replacing the ones there now",
        "items": {
            "type": "object",
            "properties": {
                "day_of_week": {"type": "integer", "minimum": 0, "maximum": 6, "description": "0 is Sunday"},
                "time": _s("24-hour time, HH:MM"),
            },
            "required": ["day_of_week", "time"],
            "additionalProperties": False,
        },
    },
    "active": {"type": "boolean", "description": "False stops the schedule (default true)"},
    "name": _s("Name of the schedule"),
}


@tool(
    "tico_social_queue_set",
    "Set the recurring weekly Social posting schedule that queued posts go out on. For owners, admins, and bots the "
    "company lets post to Social on their own.",
    QUEUE,
    required=("timezone", "slots"),
    writes=True,
)
def social_queue_set(api, args):
    return api.call(
        "PUT", "social/queue/slots", {field: args[field] for field in QUEUE if field in args}, key=_key(args)
    )


def _json(name, flag):
    return Arg(name, flag, type=json.loads, action="store", metavar="JSON")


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
    Command(
        "social upload",
        "upload an image or video for a post",
        example="tico social upload reports/launch.png",
    ),
    Command("social post-get", "read one post", example="tico social post-get post-1"),
    Command(
        "social post-update",
        "edit or reschedule a post",
        args=(
            _json("platforms", "--platforms"),
            _json("media_items", "--media-items"),
            _json("platform_specific_data", "--platform-specific-data"),
        ),
        example="tico social post-update post-1 --scheduled-for 2027-01-02T09:00:00-08:00",
    ),
    Command("social post-delete", "delete a scheduled post", example="tico social post-delete post-1"),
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
    Command(
        "social queue-set",
        "set the recurring posting schedule",
        args=(
            Arg("timezone", "--timezone"),
            _json("slots", "--slots"),
            Arg("active", "--active", action="store_const", const=True),
            Arg("active", "--paused", action="store_const", const=False),
        ),
        exclusive=(("active",),),
        example='tico social queue-set --timezone Etc/UTC --slots \'[{"day_of_week":1,"time":"09:30"}]\'',
    ),
)
