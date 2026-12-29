# pyright: strict
"""The answers of the Email sending routes (backend/openapi_v2.py gathers them)."""

from typing import Any

from ..api_contract import ref
from ._base import SCHEMAS, items, obj

# A policy's settings (backend/modules/channels/mail/email_sending.py DEFAULTS), with the values update_policy allows.
_SETTINGS: dict[str, Any] = {
    "mode": {"enum": ["on_their_own", "ask_first", "never"]},
    "what": {"enum": ["replies_only", "replies_and_new"]},
    "to": {"enum": ["anyone", "known_addresses", "internal"]},
    "daily_cap": "i",
    "mailbox_daily_cap": "i",
    "company_daily_cap": "i",
    "max_outside_recipients": "i",
    "pacing_seconds": "i",
    "undo_seconds": "i",
    "ask_new_address": "b",
    "ask_attachments": "b",
    "ask_many_recipients": "b",
    "ask_outside_cc": "b",
    "ask_legal_money": "b",
    "ask_lint": "b",
    "second_review": "b",
    "blocked_recipients": items("s"),
    "owner_handles": items("s"),
    "who_can_ok": {"enum": ["bot_managers", "inbox_admins", "named_people"]},
    "approvers": items("s"),
}
_LAYER: dict[str, Any] = {"enum": ["company", "inbox", "bot"]}

SCHEMAS.update(
    {
        # One layer as saved (email_sending.policy_view): only the settings it sets, each absent one inherited; empty
        # when the layer saved nothing.
        "EmailPolicySaved": obj({**_SETTINGS, "updated_at": "s", "updated_by": "s"}, required=[]),
        # What applies once the company, inbox and bot layers are combined (email_sending.effective): every setting.
        "EmailPolicyEffective": obj(
            {
                **_SETTINGS,
                "recipient_rules": items(obj({"value": "s", "source": _LAYER})),
                "approval_rules": items(obj({"value": "s", "approvers": items("s"), "source": _LAYER})),
                "sources": {
                    "type": "object",
                    "additionalProperties": _LAYER,
                    "description": "the layer each setting comes from",
                },
                "company_restrictions_set": "b",
            }
        ),
        "EmailSendingPolicy": obj(
            {
                "company": ref("EmailPolicySaved"),
                "inbox": ref("EmailPolicySaved"),
                "bot": ref("EmailPolicySaved"),
                "effective": ref("EmailPolicyEffective"),
            }
        ),
        "EmailSend": obj(
            {
                "id": "s",
                "mailbox": "s",
                "actor": "s",
                "bot": "s",
                "via": "s",
                "automation_action_id": "n",
                "calendar_action_id": "n",
                "content_sha256": "s",
                "body_sha256": "s",
                "subject": "s",
                "approval_id": "s",
                "task_id": "n",
                "approval_task_id": "n",
                "state": "s",
                "created_at": "s",
                "send_after": "s",
                "claimed_at": "n",
                "finished_at": "n",
                "provider_message_id": "n",
                "detail": "s",
                "draft_id": "s",
                "thread_id": "n",
                "reply_to_id": "n",
                "recipients": items("s"),
                "attachments": items("o"),
                "decision": "o",
                "classification": "o",
            }
        ),
        "EmailSendResult": obj(
            # `draft` on a cancel of a send frozen from a draft: the draft is kept in Gmail.
            {"send": ref("EmailSend"), "draft": obj({"id": "s", "kept": "b", "detail": "s"})},
            required=("send",),
        ),
        "EmailSendDetail": obj(
            {
                "send": ref("EmailSend"),
                "body": "s",
                "bodies": items("o"),
                "preview_complete": "b",
                # The frozen copy's To, Cc and Bcc apart (send.recipients is all of them); empty once it is gone.
                "to": items("s"),
                "cc": items("s"),
                "bcc": items("s"),
                # What the OK sends back (POST /api/v2/tasks/{tid}/asks/{rid}/ok); null when the send has no OK to give.
                "shown_hash": "n",
                # The later day a send still to go is held for (its matter's not before); null when it has none.
                "not_before": "n",
            }
        ),
        "EmailSendList": obj({"sends": items(ref("EmailSend")), "next_cursor": "n"}),
        "EmailSuppressionList": obj({"recipients": items("o"), "next_cursor": "n"}),
    }
)
