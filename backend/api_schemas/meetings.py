# pyright: strict
"""The answers of the Meetings routes (backend/openapi_v2.py gathers them)."""

from typing import Any

from ..api_contract import ref
from ._base import SCHEMAS, items, obj

# The sections a meeting's items are listed in (meeting_items.SECTIONS).
MEETING_ITEM_SECTIONS = ('doc', 'task', 'feature')


# One item on a meeting (backend/modules/channels/calls/meeting_items.py view): a task, doc or feature line.
# A task id this viewer cannot read is null (task_references.redact).
def _meeting_item(sections: tuple[str, ...]) -> dict[str, Any]:
    return obj(
        {
            'id': 's',
            'meeting_id': 's',
            'section': {'type': 'string', 'enum': list(sections)},
            'text': 's',
            'detail': 'o',
            'quote': 's',
            'at_ms': {'type': ['integer', 'null']},
            'status': {'type': 'string', 'enum': ['proposed', 'pushed', 'dismissed']},
            'version': 'i',
            'created_by': 's',
            'updated_by': 'n',
            'pushed_at': 'n',
            'result_ref': 'n',
            'proposed_task_id': 'n',
            'created_at': 's',
            'updated_at': 's',
        }
    )


GRANOLA_SKIP_REASONS = {
    "type": "object",
    "additionalProperties": {"type": "integer"},
    "description": "Skipped items in the last attempt, by fixed code and step",
}


GRANOLA_ERROR_DETAIL = {
    "type": ["object", "null"],
    "additionalProperties": False,
    "description": "Fixed facts about the last failure or skip; never provider text",
    "properties": {
        "step": {"type": "string"},
        "http_status": {"type": ["integer", "null"]},
        "rpc_code": {"type": ["integer", "null"]},
        "tool_error": {"type": "boolean"},
        "retry_after": {"type": ["integer", "null"]},
        "signal": {"type": ["string", "null"], "enum": ["rate limit", "slow down", "too many requests", None]},
        "batch": {"type": ["integer", "null"]},
    },
}


SCHEMAS.update(
    {
        "GranolaStatus": obj(
            {
                "mode": {"type": "string", "enum": ["account", "api_key", "off"]},
                "connected": "b",
                "email": "n",
                "plan_hint": {"type": ["string", "null"], "enum": ["free", "paid", None]},
                "last_synced_at": "n",
                "last_error": "n",
                "imported_count": "i",
                "needs_signin": "b",
                "syncing": "b",
                "skipped": "i",
            },
            skip_reasons=GRANOLA_SKIP_REASONS,
            last_error_detail=GRANOLA_ERROR_DETAIL,
        ),
        "GranolaSignIn": obj(
            {
                "state": "s",
                "mode": "s",
                "connected": "b",
                "email": "n",
                "plan_hint": "n",
                "last_synced_at": "n",
                "last_error": "n",
                "imported_count": "i",
                "needs_signin": "b",
                "syncing": "b",
                "skipped": "i",
            },
            skip_reasons=GRANOLA_SKIP_REASONS,
            last_error_detail=GRANOLA_ERROR_DETAIL,
        ),
        "GranolaDevice": obj(
            {
                "user_code": "s",
                "verification_uri": "s",
                "verification_uri_complete": "s",
                "expires_in": "i",
                "interval": "i",
            },
            required=["user_code", "verification_uri", "expires_in", "interval"],
        ),
        "GranolaSync": obj(
            {"state": {"type": "string", "enum": ["syncing", "recent", "off", "needs_signin"]}, "last_synced_at": "n"}
        ),
        "GranolaDisconnect": obj({"ok": "b"}),
        "MeetingSearch": obj({"results": "a", "next_offset": {"type": ["integer", "null"]}, "mode": "s"}),
        # A meeting as media.view answers it: the list, a review and the detail (which adds transcript_sources). The
        # stored metadata comes first and varies by where the meeting came from, so its fields are optional; the
        # fields view computes are always there.
        "ReviewedMeeting": obj(
            {
                "id": "s",
                "title": "s",
                "review_state": {"type": "string", "enum": ["pending", "live", "dismissed"]},
                "notes": {"type": "string", "description": "What the meeting's source wrote"},
                "transcript_readable": "s",
                "meeting_context": "s",
                "delivery": obj({"destination": "s", "status": "s", "task_id": "n"}, required=[])
                | {"type": ["object", "null"], "description": "Its send to a bot, if any (media.deliver)"},
                "sent": obj({"task": "n", "bot": "n", "sent_by": "n"}, required=[])
                | {"type": ["object", "null"], "description": "The task and bot it was sent to"},
                "private": {"type": "boolean", "description": "Only who was in it, its owner and the company's owner"},
                "version": {"type": "integer", "description": "The meeting's version: a stale edit is refused"},
                "turns": items(
                    obj(
                        {"speaker": "n", "start_ms": {"type": ["number", "null"]}, "text": "s"},
                        required=["text"],
                    )
                ),
                "can_edit": "b",
                "outcome": obj(
                    {
                        "bot": "n",
                        "task_id": "n",
                        "status": "s",
                        "summary": "s",
                        "updated_at": "s",
                        # With a task the reader may see (note_outcomes.outcome): its follow-ups, counted and listed.
                        "followups": "i",
                        "completed_followups": "i",
                        "open_followups": "i",
                        "tasks": items(obj({"id": "s", "title": "s", "status": "s"})),
                    },
                    required=["bot", "task_id", "status", "summary"],
                ),
                "outbox": obj({name: "a" for name in MEETING_ITEM_SECTIONS}),
                "live_meeting_id": "n",
                "kind": "s",
                "owner": "n",
                "started": "n",
                "created": "n",
                "duration_ms": {"type": ["number", "null"]},
                "note": {"type": ["string", "null"], "description": "The person's own notes, edited in place"},
                "preview": "n",
                "participants": items(obj({"name": "n", "email": "n", "person_id": "n"}, required=[])),
                "media_url": "n",
                "voice_text": "n",
                # GET /api/v2/meetings/{id} only: each source's newest transcript (imports.py transcript_import).
                "transcript_sources": items(
                    obj(
                        {
                            "id": "i",
                            "source": "s",
                            "resource_type": {"type": "string", "enum": ["call", "meeting"]},
                            "transcript_index": "i",
                            "source_updated_at": "s",
                            "text": "s",
                            "turns": items(
                                obj({"text": "s", "start_ms": "i", "end_ms": "i", "speaker": "s", "side": "s"})
                            ),
                            "summary": "s",
                            "primary": {
                                "type": "boolean",
                                "description": "The transcript the meeting's own text came from",
                            },
                        }
                    )
                ),
            },
            required=[
                "id",
                "title",
                "review_state",
                "notes",
                "transcript_readable",
                "meeting_context",
                "delivery",
                "version",
                "turns",
                "can_edit",
                "outcome",
                "outbox",
                "live_meeting_id",
            ],
        ),
        "MeetingReviewList": obj({"meetings": items(ref("ReviewedMeeting")), "count": "i", "pending_count": "i"}),
        # One place meetings come from (media.py sources): Import and Close always, then each importer that is on.
        "MeetingSource": obj(
            {
                "id": {"type": "string", "description": "import, close, or an importer's source (zoom, granola...)"},
                "name": "s",
                "status": {"type": "string", "enum": ["available", "needs_setup", "syncing", "delayed", "error"]},
                "last_succeeded_at": "n",
                "last_attempt": "n",
                "last_import": "n",
                "pending": "i",
                "imported": "i",
                "error_code": "s",
                "error": {"type": "string", "description": "Why an importer fails, in words; empty when it does not"},
            },
            required=["id", "name", "status", "last_succeeded_at"],
        ),
        "MeetingSourceList": obj({"sources": items(ref("MeetingSource"))}),
        # One meeting importer and how it is doing (meeting_importers.py); the owner's Settings read.
        "MeetingImporter": obj(
            {
                "source": "s",
                "name": "s",
                "enabled": "b",
                "runner_id": {"type": "string", "description": "The computer that runs it; empty when none is chosen"},
                "runner_label": "s",
                "status": {"type": "string", "enum": ["off", "waiting", "syncing", "delayed", "error"]},
                "last_succeeded_at": "n",
                "last_attempt": "n",
                "last_import": "n",
                "imported_total": "i",
                "error_code": "s",
                "error": "s",
                "setup": obj({"file": "s", "keys": items("s"), "doc": "s"})
                | {"description": "Where its credentials go on that computer: the file, its keys and the setup doc"},
            }
        ),
        "MeetingImporterComputer": obj({"id": "s", "label": "s", "platform": "s", "online": "b", "last_seen_at": "n"}),
        "MeetingImporterList": obj(
            {"importers": items(ref("MeetingImporter")), "computers": items(ref("MeetingImporterComputer"))}
        ),
        "MeetingImporterSaved": obj({"ok": "b"}),
        "MeetingReviewPreferences": obj(
            {
                "auto_share": {"type": ["boolean", "null"]},
                "review_default": {"type": "string", "enum": ["review", "auto"]},
                "effective_auto_share": "b",
            }
        ),
        'MeetingTaskProposalAccepted': obj(
            {'item': obj({'id': 's', 'proposed_task_id': 'n', 'result_ref': 'n', 'status': 's'}), 'pushed': 'b'}
        ),
        'MeetingTaskLink': obj(
            {
                'task_id': 's',
                'number': {'type': ['integer', 'null']},
                'title': 's',
                'status': 's',
                'kind': {'enum': ['linked', 'sent', 'proposal']},
                'created_by': 's',
            }
        ),
        'MeetingTaskLinks': obj({'tasks': items(ref('MeetingTaskLink')), 'next_cursor': 'n'}),
        'MeetingTaskLinkBatch': obj(
            {
                'tasks': items(ref('MeetingTaskLink')),
                'next_cursor': 'n',
                'results': items(obj({'status': {'enum': [200, 404]}})),
            }
        ),
        'MeetingTaskRemoved': obj({'ok': 'b'}),
        # An item by id (an edit or a send) can be a legacy decision or question row: never listed, still answered.
        'MeetingItem': _meeting_item((*MEETING_ITEM_SECTIONS, 'decision', 'question')),
        # A listed item: the listing holds the current sections only.
        'MeetingListedItem': _meeting_item(MEETING_ITEM_SECTIONS),
        # GET /api/v2/meetings/{rid}/items (meeting_items.listing).
        'MeetingItems': obj(
            {
                'id': 's',
                'can_send': 'b',
                'can_push': 'b',
                'audience': {
                    'type': ['array', 'null'],
                    'items': {'type': 'string'},
                    'description': 'A private meeting: who may read what is sent from it; null for a team one',
                },
                'sections': obj({name: items(ref('MeetingListedItem')) for name in MEETING_ITEM_SECTIONS}),
                'counts': obj({'proposed': 'i'}),
            }
        ),
        'MeetingItemResult': obj({'item': ref('MeetingItem')}),
        'MeetingItemSent': obj(
            {
                'item': ref('MeetingItem'),
                'pushed': {'type': 'boolean', 'description': 'false: it was sent before, and this is its task'},
            }
        ),
        # POST /api/v2/meetings/import (backend/imports.py file_meeting).
        'MeetingImported': obj(
            {
                'id': 's',
                'status': {'type': 'string', 'enum': ['done', 'deleted']},
                'existing': 'b',
                'changed': 'b',
                'title': 's',
                'kind': 's',
                'turns': 'i',
                'review_state': 's',
                'link': 's',
                'sent': obj({'bot': 's', 'task': 'n'}),
            },
            required=['id', 'status', 'existing', 'changed'],
        ),
    }
)
