# pyright: strict
"""The answers of the Pipelines routes (backend/openapi_v2.py gathers them)."""

from ..api_contract import ref
from ._base import SCHEMAS, items, obj

STAGE_SIDE = {
    "type": "boolean",
    "description": "A side stage is a work stage that tasks enter and leave by hand. It follows a main work stage.",
}
STAGE_PLACE = obj({"id": "s", "name": "s", "side": "b"})
# A stage's Skip this stage when, saved in the same transaction as the record (pipeline_settings._write_skip_rules).
STAGE_SKIP_RULE = {
    "type": ["object", "null"],
    "properties": {
        "question": {"type": ["string", "null"], "maxLength": 1000},
        "rule_id": {"type": ["string", "null"]},
        "revision": {"type": ["integer", "null"], "minimum": 1},
    },
    "description": "Left out, the stage's Skip this stage when stays. null retires it. A question adds or changes it; "
    "an empty question retires it. rule_id and revision are the rule as you read it (none: you read no rule): one "
    "added, changed or retired since answers 409 rule_changed and nothing is saved",
}

SCHEMAS.update(
    {
        "PipelineSettingsInput": obj(
            {
                "settings_version": {"type": ["integer", "null"]},
                "stages": items(
                    obj(
                        {
                            "side": STAGE_SIDE,
                            "unblock_when_blocker_at": {"type": ["string", "null"]},
                            "skip_rule": STAGE_SKIP_RULE,
                        },
                        required=[],
                    )
                ),
            },
            required=[],
        ),
        "PipelineSettingsStage": obj(
            {
                "id": "s",
                "name": "s",
                "purpose": "s",
                "owner": "n",
                "side": STAGE_SIDE,
                "by_hand": "b",
                "requests_move_on": "b",
                "unblock_when_blocker_at": {"type": ["string", "null"]},
                "on_enter": "o",
                "requirements": items("o"),
            },
            required=[
                "id",
                "name",
                "purpose",
                "owner",
                "side",
                "by_hand",
                "requests_move_on",
                "on_enter",
                "requirements",
            ],
        ),
        "PipelineSettings": obj(
            {
                "id": "s",
                "name": "s",
                "settings_version": "i",
                "stages": items(ref("PipelineSettingsStage")),
                "done": {"oneOf": [STAGE_PLACE, {"type": "null"}]},
                "closed": {"oneOf": [STAGE_PLACE, {"type": "null"}]},
            }
        ),
        "PipelineSettingsResult": obj({"pipeline": ref("PipelineSettings")}, required=["pipeline"]),
        "PipelineSettingsList": obj({"pipelines": items(ref("PipelineSettings"))}),
        "PipelineLog": obj(
            {
                "log": items(
                    obj(
                        {
                            "at": "s",
                            "text": "s",
                            "task_id": "n",
                            "by": "n",
                            "why": "s",
                            # A pipeline save's line: the settings_version it made and every change, one line each.
                            "version": {"type": ["integer", "null"]},
                            "changes": items("s"),
                        },
                        required=["at", "text", "task_id", "by", "why"],
                    )
                ),
                "learned": items(obj({"at": "s", "text": "s"})),
            }
        ),
        "PipelineVisits": obj(
            {
                "visits": items(
                    obj(
                        {
                            "id": "s",
                            "task_id": "s",
                            "number": {"type": ["integer", "null"]},
                            "stage_id": "s",
                            "entered_at": "s",
                            "entered_how": "s",
                            "left_at": "n",
                            "how": "n",
                            "by_id": "n",
                        }
                    )
                ),
                "next_after": {
                    "type": ["string", "null"],
                    "description": "The next page's `after` while there is more; null on the last page",
                },
                "cursor": {
                    "type": ["string", "null"],
                    "description": "Where this page ended: pass it as `after` later to read only newer visits",
                },
            }
        ),
        "PipelineEvents": obj(
            {
                "events": items(
                    obj(
                        {
                            "id": "s",
                            "task_id": "s",
                            "number": {"type": ["integer", "null"]},
                            "at": "s",
                            "actor_id": "n",
                            "kind": "s",
                            "old": "n",
                            "new": "n",
                        }
                    )
                ),
                "tasks": {
                    "type": "object",
                    "description": "Lean task summaries keyed by task_id when `include=tasks` is requested",
                    "additionalProperties": obj(
                        {
                            "id": "s",
                            "number": {"type": ["integer", "null"]},
                            "title": "s",
                            "status": "s",
                            "stage_id": "n",
                            "owner_id": "n",
                            "assignee_id": "n",
                            "requester_id": "n",
                            "created_at": "n",
                            "note": "s",
                            "links": items("o"),
                            "roles": "o",
                        },
                        required=["id"],
                    ),
                },
                "next_after": {
                    "type": ["string", "null"],
                    "description": "The next page's `after` while there is more; null on the last page",
                },
                "cursor": {
                    "type": ["string", "null"],
                    "description": "Where this page ended: pass it as `after` later to read only newer events",
                },
            },
            required=["events", "next_after", "cursor"],
        ),
        "CompanyFloor": obj(
            {
                "pipelines": items(
                    obj(
                        {
                            "id": "s",
                            "name": "s",
                            "manager_id": "n",
                            "in": obj({"day": "i", "week": "i"}),
                            "out": obj({"day": "i", "week": "i"}),
                            "moved_into": items({"type": "string"}),
                            "stages": items(
                                obj(
                                    {
                                        "id": "s",
                                        "name": "s",
                                        "count": "i",
                                        "needs_you": "i",
                                        "owners": items(obj({"actor": "s", "count": "i", "needs_you": "i"})),
                                        "more": obj({"owners": "i", "count": "i"}),
                                        "into": "n",
                                    }
                                )
                            ),
                        }
                    )
                )
            }
        ),
        "ReleaseSchedule": obj(
            {
                "on": "b",
                "times": items({"type": "string"}),
                "bot": "s",
                "writer": "s",
                "zone": "s",
                "release_manager": "n",
                "technical_writer": "n",
                "next": "n",
                "last": {"type": ["object", "null"]},
                "pending": {"type": "integer", "description": "Open tasks you may read waiting for a release"},
                "can_change": "b",
                "can_release": "b",
            }
        ),
        "ReleaseNowResult": obj(
            {
                "sent": "b",
                "reason": {"enum": ["no_release_manager", "already_open", None]},
                "task": {
                    "type": ["string", "null"],
                    "description": "The task filed, or the open one when you may read it",
                },
                "tasks": {"type": "integer", "description": "Open tasks you may read waiting for a release"},
            }
        ),
    }
)
