# pyright: strict
"""The answers of the Pipelines routes (backend/openapi_v2.py gathers them)."""

from ..api_contract import ref
from ._base import SCHEMAS, items, obj

# pipeline_settings.MOST_SNOOZES and LONGEST_SNOOZE_HOURS (test_snooze_limits holds them equal).
MOST_SNOOZES = 100
LONGEST_SNOOZE_HOURS = 24 * 366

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
                "max_snoozes": {
                    "type": ["integer", "null"],
                    "minimum": 1,
                    "maximum": MOST_SNOOZES,
                    "description": "How many times a bot may snooze a task in one stage; null is 3. Left out, it stays",
                },
                "max_snooze_hours": {
                    "type": ["integer", "null"],
                    "minimum": 1,
                    "maximum": LONGEST_SNOOZE_HOURS,
                    "description": "The furthest end a bot's snooze may have, in hours; null for no limit. Left out, "
                    "it stays",
                },
                "stages": items(obj({"side": STAGE_SIDE, "skip_rule": STAGE_SKIP_RULE}, required=[])),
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
                "task_limit": {"type": ["integer", "null"]},
                "on_enter": "o",
                "requirements": items("o"),
            }
        ),
        "PipelineSettings": obj(
            {
                "id": "s",
                "name": "s",
                "settings_version": "i",
                "max_snoozes": {
                    "type": ["integer", "null"],
                    "description": "How many times a bot may snooze a task in one stage; null is 3",
                },
                "max_snooze_hours": {
                    "type": ["integer", "null"],
                    "description": "The furthest end a bot's snooze may have, in hours; null for no limit",
                },
                "stages": items(ref("PipelineSettingsStage")),
                "done": {"oneOf": [STAGE_PLACE, {"type": "null"}]},
                "closed": {"oneOf": [STAGE_PLACE, {"type": "null"}]},
            }
        ),
        "PipelineSettingsResult": obj(
            {"pipeline": ref("PipelineSettings"), "notes": items("s")}, required=["pipeline"]
        ),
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
        "FactoryMap": obj(
            {
                "factories": items(obj({"id": "s", "name": "s", "goal": "s", "manager_id": "n", "done": "i"})),
                "pipelines": items(
                    obj(
                        {
                            "id": "s",
                            "name": "s",
                            "factory_id": "n",
                            "open": "i",
                            "files_into": items({"type": "string"}),
                            "mark": {"enum": ["cant_run", "needs_person", None]},
                        }
                    )
                ),
            }
        ),
        "CompanyFloor": obj(
            {
                "factories": items(
                    obj(
                        {
                            "id": "n",
                            "name": "s",
                            "manager_id": "n",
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
                                                    "owners": items(
                                                        obj({"actor": "s", "count": "i", "needs_you": "i"})
                                                    ),
                                                    "more": obj({"owners": "i", "count": "i"}),
                                                    "into": "n",
                                                }
                                            )
                                        ),
                                    }
                                )
                            ),
                        }
                    )
                )
            }
        ),
        "FactoryCreated": obj({"factory": obj({"id": "s", "name": "s", "goal": "s"}, required=["id", "name"])}),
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
