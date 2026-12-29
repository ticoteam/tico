# pyright: strict
"""The answers of the Rules routes (backend/openapi_v2.py gathers them)."""

from ..api_contract import ref
from ._base import SCHEMAS, items, obj

_RULE_IDS = items({'type': 'string'})


SCHEMAS['RulesByTeammate'] = obj(
    {
        'rules': items(
            obj(
                {
                    'id': 's',
                    'kind': {'enum': ['internal', 'external']},
                    'text': 's',
                    'if_broken': {'enum': ['block', 'escalate', 'warn', None]},
                    'can_edit': 'b',
                }
            )
        ),
        'bots': items(obj({'slug': 's', 'who': _RULE_IDS, 'with': _RULE_IDS})),
        'people': items(obj({'id': 's', 'who': _RULE_IDS, 'with': _RULE_IDS})),
    }
)


_OBJ_N = {"type": ["object", "null"]}
_INT_N = {"type": ["integer", "null"]}

# A due date as a list reads it (rule_due.py views): its status today and the occurrences still open.
_DUE = obj(
    {
        "id": "s",
        "rule_id": "s",
        "title": "s",
        "basis": "s",
        "task_id": "n",
        "first_due_on": "s",
        "repeats": "s",
        "timezone": "s",
        "owner": "n",
        "routine_id": "n",
        "task_days": _INT_N,
        "ended_on": "n",
        "retired_at": "n",
        "due_on": "s",
        "status": "s",
        "open": "i",
        "history": "a",
    },
    required=["id", "due_on", "status", "repeats"],
)

SCHEMAS.update(
    {
        "RuleView": obj(
            {
                "id": "s",
                "kind": {"enum": ["internal", "external"]},
                "text": "s",
                "description": "n",
                "who": _OBJ_N,
                "with": _OBJ_N,
                # Who an external rule is from (backend/org_rules.py `_view`, a rule_sources row); null on internal ones.
                "source": {
                    "anyOf": [
                        obj(
                            {
                                "id": "s",
                                "name": "s",
                                # Read from the organization's stored rule_source (backend/entities/store.py
                                # _SOURCE_SQL); written only as one of SOURCE_KINDS.
                                "kind": {
                                    "type": ["string", "null"],
                                    "description": "vendor, customer, government or other",
                                },
                            }
                        ),
                        {"type": "null"},
                    ]
                },
                "if_broken": {"enum": ["block", "escalate", "warn", None]},
                "reviewer": _OBJ_N,
                "exact_check": _OBJ_N,
                "status": "s",
                "suggested_by": "n",
                "decided_by": "n",
                "decided_at": "n",
                "version": "i",
                "created_at": "s",
                "updated_at": "s",
                "due": items(
                    obj(
                        {"id": "s", "title": "s", "basis": "s", "due_on": "s", "status": "s", "repeats": "s"},
                        required=["id", "due_on", "status"],
                        task_days=_INT_N,
                    )
                ),
                "due_more": "i",
                "can_edit": "b",
                "cite": {
                    "type": "object",
                    "description": "The part of a document it rests on; quote only where readable",
                },
            },
            required=["id", "kind", "text", "status", "version", "due", "due_more", "can_edit"],
        ),
        "RuleList": obj(
            {"rules": items(ref("RuleView")), "next_cursor": "n", "bot": "s", "settings": "a"},
            required=["rules", "next_cursor"],
        ),
        "RuleAdded": {
            "anyOf": [
                ref("RuleView"),
                obj({"rule": {"type": "null"}, "dropped": obj({"reason": "s", "file_id": "s"})}),
            ],
            "description": "The rule as added; or, when its quote is not in its file, no rule and why it was dropped",
        },
        "RuleDecided": obj(
            {"rule": ref("RuleView"), "due": items(_DUE)},
            required=["rule", "due"],
        ),
        "RuleCounts": obj(
            {
                "internal": "i",
                "external": "i",
                "due": "i",
                "suggested": "i",
                "constitution": {
                    "type": ["object", "null"],
                    "properties": {"id": {"type": "string"}, "title": {"type": "string"}},
                    "required": ["id", "title"],
                    "description": "The company's constitution doc (no body), or null",
                },
            }
        ),
        "RuleHistory": obj(
            {
                "versions": items(obj({"id": "s", "created_at": "s", "actor": "s"}, required=["id", "created_at"])),
                "versions_next": "n",
                "holds": items(obj({"id": "s", "state": "s"}, required=["id"])),
                "holds_next": "n",
            },
            required=["versions", "versions_next", "holds", "holds_next"],
        ),
        "RuleDueList": obj(
            {
                "due": items(
                    obj(
                        {
                            **_DUE["properties"],
                            "rule": obj(
                                {"id": "s", "text": "s", "kind": "s", "source": _OBJ_N}, required=["id", "text"]
                            ),
                            "can_edit": "b",
                            "can_satisfy": "b",
                        },
                        required=["id", "due_on", "status", "repeats", "rule"],
                    )
                ),
                "next_cursor": "n",
            },
        ),
        "RuleDue": {
            **obj(
                {
                    **_DUE["properties"],
                    "rule": obj({"id": "s", "text": "s", "kind": "s", "status": "s"}, required=["id", "text"]),
                    "can_edit": "b",
                    "can_satisfy": "b",
                    "open_days": {**items("s"), "description": "The open occurrences, oldest first, at most 20"},
                    "replaces": "n",
                    "replaced_by": {"type": ["string", "null"], "description": "The row an edit started from this one"},
                    "chain": items(obj({"id": "s", "satisfied": "a"}, required=["id"])),
                },
                required=[
                    "id",
                    "due_on",
                    "status",
                    "repeats",
                    "rule",
                    "can_edit",
                    "can_satisfy",
                    "open_days",
                    "replaced_by",
                ],
            ),
            "description": "One due date in full: its status, open occurrences and its chain of edits",
        },
        "RuleDueSaved": {
            **obj({**_DUE["properties"], "replaces": "n"}, required=["id", "due_on", "status", "repeats"]),
            "description": "The due date as saved; an edit that started a new row names the row it replaces",
        },
        "RuleDueRemoved": obj({"id": "s", "retired_at": "s"}),
        "RuleDueSatisfied": obj(
            {"due": ref("RuleDueSaved"), "satisfied": "s", "mark": "o", "state": "s"},
            required=["due", "satisfied", "mark"],
        ),
        "RuleSource": obj({"id": "s", "name": "s", "kind": "s"}, required=["id", "name"]),
        "RuleSources": obj({"sources": items(ref("RuleSource")), "next_cursor": "n"}),
        "RuleSourceSaved": obj({"source": ref("RuleSource")}),
        "RuleDocumentRead": obj(
            {
                "task_id": "s",
                "source": obj({"id": "s", "name": "s", "kind": "s"}, required=["id", "name"]),
                "file": obj({"id": "s", "version": _INT_N, "title": "n"}, required=["id"]),
                "suggested_who": "o",
                "truncated": "b",
                "screening": "n",
                "existing": "b",
            },
            required=["task_id", "existing"],
        ),
        "RuleBreaks": obj(
            {
                "tally": obj({"breaks": "i", "block": "i", "pass": "i", "open": "i"}),
                "breaks": items({"type": "object"}),
            }
        ),
        # A write a company rule held (org_rule_check.held_answer): nothing was sent. `held` is the hold as its author
        # reads it (view_hold) and the reason they were told.
        "HeldWrite": obj(
            {
                "held": obj(
                    {
                        "id": "s",
                        "reason": "s",
                        "state": "s",
                        "can_withdraw": "b",
                        "too_large": {"type": "boolean", "description": "The check could not read the whole text"},
                    },
                    required=["id", "reason", "state", "can_withdraw"],
                )
            }
        ),
        "RuleHolds": obj(
            {
                "holds": items(obj({"id": "s", "state": "s", "created_at": "s"}, required=["id", "state"])),
                "next_cursor": "n",
            }
        ),
        "RuleGroups": obj(
            {
                "groups": items(obj({"key": "s", "label": "s", "count": "i"})),
                "wakes": items(obj({"id": "s", "name": "s", "enabled": "b"}, required=["id", "name", "enabled"])),
                "automations": items(obj({"id": "s", "name": "s", "enabled": "b"}, required=["id", "name", "enabled"])),
                "built_in": items(obj({"name": "s", "what": "s"}, required=["name"])),
            }
        ),
        "StageRuleView": obj(
            {
                "id": "s",
                "name": "s",
                "pipeline_id": "s",
                "pipeline_name": "s",
                "stages": items("s"),
                "stage_names": items("s"),
                "scope": {"enum": ["stage", "pipeline", "company"]},
                "event": "s",
                "events": items("s"),
                "timer": _OBJ_N,
                "cond": _OBJ_N,
                "jev": "n",
                "then": "s",
                "then_params": _OBJ_N,
                "reason": "n",
                "status": "s",
                "revision": "i",
                "created_by": "s",
                "updated_at": "s",
                "can_edit": "b",
                "not_acting": "n",
                "suggests": "n",
            },
            required=[
                "id",
                "name",
                "pipeline_id",
                "stages",
                "scope",
                "event",
                "then",
                "status",
                "revision",
                "can_edit",
            ],
        ),
        "StagePreviewAnswer": obj(
            {
                "pipeline_id": "s",
                "stage_id": "s",
                "items": items(
                    obj(
                        {
                            "task_id": "s",
                            "title": "s",
                            "status": "s",
                            "current_stage_id": "n",
                            "gates_met": {"type": ["boolean", "null"]},
                            "skip_result": {"enum": ["skips", "runs", "vetoed", None]},
                            "skip_reason": "n",
                            "veto_reason": "n",
                            "previous_skip_result": {"enum": ["skips", "runs", "vetoed", None]},
                            "exit_result": {"enum": ["ready", "not_yet", None]},
                            "exit_reason": "n",
                            "failed_parts": items("s"),
                            "previous_exit_result": {"enum": ["ready", "not_yet", None]},
                            "watch_results": items(
                                obj(
                                    {
                                        "rule_id": "s",
                                        "name": "s",
                                        "do": "s",
                                        "result": {"enum": ["fires", "quiet", "unsure", "unavailable"]},
                                        "reason": "n",
                                        "free": "b",
                                    }
                                )
                            ),
                        }
                    )
                ),
                "open_impact": obj(
                    {
                        "open_tasks_in_stage": "i",
                        "could_leave_now": "i",
                        "open_tasks_before_stage": "i",
                        "could_skip_now": "i",
                        "evaluated": obj(
                            {"tasks": "i", "skips": "i", "runs": "i", "vetoed": "i", "ready": "i", "not_yet": "i"}
                        ),
                    }
                ),
                "truncated_or_capped": "b",
                "notices": items("s"),
            }
        ),
        "StageRuleList": obj(
            {
                "items": items(ref("StageRuleView")),
                "built_in": items(obj({"name": "s", "what": "s"}, required=["name"])),
                "may_add": "b",
                "may_suggest": "b",
            }
        ),
    }
)

SCHEMAS.update(
    {
        # backend/org_rules.py bot_rules: a bot's Rules tab, its settings as sentences, then each kind's page of rules.
        "BotRules": obj(
            {
                "bot": "s",
                "settings": items(
                    obj(
                        {
                            "text": "s",
                            "source": "s",
                            "edit": {"type": ["object", "null"], "description": "Where it is changed"},
                        },
                        required=["text", "source"],
                    )
                ),
                "internal": obj(
                    {"rules": items(ref("RuleView")), "next_cursor": "n"}, required=["rules", "next_cursor"]
                ),
                "external": obj(
                    {"rules": items(ref("RuleView")), "next_cursor": "n"}, required=["rules", "next_cursor"]
                ),
            },
            required=["bot", "settings", "internal", "external"],
        ),
        # backend/rule_links.py listing: every way out, its mode, and its checked writes over `days` (null where it is
        # not covered).
        "RuleLink": obj(
            {
                "id": "s",
                "name": "s",
                "mode": {"enum": ["enforced", "informed", "not_covered"]},
                "counts": {
                    "anyOf": [
                        obj({"passed": "i", "refused": "i", "held": "i", "unchecked": "i"}),
                        {"type": "null"},
                    ]
                },
            },
        ),
        "RuleLinkList": obj({"links": items(ref("RuleLink")), "days": "i"}),
    }
)
