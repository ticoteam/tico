# pyright: strict
"""The answers of the Goals routes (backend/openapi_v2.py gathers them)."""

from .. import needs_shape
from ..api_contract import ref
from ._base import SCHEMAS, items, merge, obj

SCHEMAS.update(
    {
        # Goals and KPIs
        "Goal": obj(
            {
                "id": "s",
                "title": "s",
                "owner_id": "s",
                "parent_id": "n",
                "body": "s",
                "status": {
                    "type": ["string", "null"],
                    "description": "red, yellow, green, gray (no data), done, dropped; null while it has no colour yet",
                },
                "status_note": "s",
                "status_by_id": "n",
                "status_at": "n",
                "status_source": {
                    "type": ["string", "null"],
                    "description": "auto: worked out by the Strategy Owner; person: set by hand and kept until handed back",
                },
                "suggest_status": {
                    "type": ["string", "null"],
                    "description": "On a colour set by hand: the colour the Strategy Owner would choose, when it differs",
                },
                "suggest_note": "n",
                "suggest_at": "n",
                "rank": {"type": ["integer", "null"]},
                "created_at": "s",
                "created_by_id": "s",
                "updated_at": "s",
            },
            required=[
                "id",
                "title",
                "owner_id",
                "parent_id",
                "body",
                "status",
                "status_note",
                "status_by_id",
                "status_at",
                "status_source",
                "rank",
                "created_at",
                "created_by_id",
                "updated_at",
            ],
            owner_name={"type": "string"},
            status_by_name={"type": "string"},
            why={
                "type": "string",
                "description": "One line tying it to the company's vision; empty: not tied to the vision",
            },
            why_by_id={"type": ["string", "null"]},
            why_at={"type": ["string", "null"]},
        ),
        "GoalCheckinView": obj(
            {
                "id": "s",
                "goal_id": "s",
                "kpi_id": "n",
                "created_at": "s",
                "author": "s",
                "sender_id": "s",
                "body": "s",
                "signal": {"type": ["string", "null"], "enum": ["on_track", "at_risk", "off_track", None]},
            },
            required=["id", "goal_id", "created_at", "author", "sender_id", "body", "signal"],
            author_name={"type": "string"},
            sender_name={"type": "string"},
        ),
        "GoalProposalView": obj(
            {
                "id": "s",
                "kind": {
                    # Every kind backend/goals.py PROPOSALS files: Brand reads brand_draft from this list.
                    "enum": [
                        "goal_wording",
                        "goal_kpi",
                        "kpi_definition",
                        "kpi_target",
                        "flag",
                        "goal_why",
                        "recovery",  # retired: older rows keep the kind, nothing files one now
                        "strategy_draft",
                        "strategy_realign",
                        "brand_draft",
                    ]
                },
                "goal_id": "n",
                "kpi_id": "n",
                "payload": "o",
                "reason": "s",
                "proposed_by": "s",
                "proposed_at": "s",
                "status": {"enum": ["pending", "confirmed", "rejected"]},
                "decided_by": "n",
                "decided_at": "n",
                "decision_note": "s",
                "result": {"type": ["object", "null"]},
            },
            required=["id", "kind", "goal_id", "kpi_id", "payload", "reason", "proposed_by", "proposed_at", "status"],
            goal_title={"type": ["string", "null"]},
            kpi_name={"type": ["string", "null"]},
            card={
                "type": "object",
                "description": "What its card says beside the payload: goal_title, kpi_name; "
                "an Add a KPI suggestion's measure {name, definition, source_note, unit, direction, existing} "
                "and target_label; a new target's now_label and target_label; a new definition's or wording's "
                "changes [{label, now, proposed}]",
            },
            may_decide={"type": "boolean", "description": "Whether the caller may confirm or reject it"},
            may_reason={
                "type": "boolean",
                "description": "Whether the caller may still add the reason it "
                "was turned down: they turned it down, and it has none",
            },
        ),
        "GoalView": obj(
            {},
            required=["kpis", "children", "chain", "tasks", "events", "checkins", "proposals"],
            kpis=items(ref("Kpi")),
            children=items(ref("Goal")),
            chain=items(ref("Goal")),
            tasks=items({"type": "object"}),
            events=items({"type": "object"}),
            checkins=items(ref("GoalCheckinView")),
            proposals=items(ref("GoalProposalView")),
        ),
        "GoalResult": obj({"goal": {}}),
        "CompanyResult": obj(
            {
                "company": obj(
                    {"vision": "s", "description": "s", "updated_at": "n", "updated_by": "n", "updated_by_name": "s"}
                ),
                "may_edit": {"type": "boolean", "description": "The owner on their own click, never an admin or a bot"},
            }
        ),
        "CompanyHistory": obj(
            {
                "events": items(
                    obj(
                        {
                            "id": "s",
                            "created_at": "s",
                            "actor": "s",
                            "actor_name": "s",
                            "field": {"enum": ["vision", "description"]},
                            "old": "s",
                            "new": "s",
                        }
                    )
                )
            }
        ),
        "GoalList": obj(
            {"goals": items(ref("Goal"))},
            required=["goals"],
            owner={"type": "string"},
            chain=items(ref("Goal")),
            reports=items(ref("Goal")),
            company=items(ref("Goal")),
        ),
        "GoalTreeRow": obj(
            {},
            required=["kpis", "open_tasks"],
            kpis=items(ref("Kpi")),
            open_tasks={"type": "integer"},
            checkin={"oneOf": [ref("GoalCheckinView"), {"type": "null"}], "description": "The latest check-in"},
            may_edit={
                "type": "boolean",
                "description": "Whether the caller may set its colour and change its words (its owner, the owner of the goal it serves, or anyone above its owner)",
            },
            may_move={
                "type": "boolean",
                "description": "Whether the caller may hand it to another owner (the owner of the goal it serves, or anyone above its owner)",
            },
        ),
        "GoalTree": obj(
            {
                "goals": {},
                "owners": {
                    "type": "object",
                    "description": "{actor: {kind: company|person|bot, id, name}} for every owner",
                },
                "unaligned": {"type": "object", "description": "{actor: open tasks that serve no goal}"},
                "other_kpis": items(ref("Kpi")),
                "proposals": items(ref("GoalProposalView")),
            },
            required=["goals", "owners", "unaligned", "other_kpis", "proposals"],
        ),
        "StrategyBotView": obj({"name": "s"}, required=["name"]),
        "GoalsNeedsYou": obj(
            {
                "actor": "s",
                "items": items(
                    {
                        "type": "object",
                        "required": ["id", "kind", "title", "body", "subject", "created_at", "actions"],
                        "additionalProperties": True,
                        "properties": {
                            "id": {"type": "string", "description": "<kind>:<what it is about>"},
                            "title": {"type": "string"},
                            "body": {"type": ["string", "null"]},
                            "subject": {
                                "oneOf": [
                                    obj({"type": {"enum": ["proposal", "kpi", "strategy"]}, "id": "s"}),
                                    {"type": "null"},
                                ],
                                "description": "The one thing it is about; null for an ask standing for several things",
                            },
                            "created_at": {
                                "type": ["number", "null"],
                                "description": "When its task was filed; null while it is not filed yet",
                            },
                            "actions": items({"enum": list(needs_shape.ACTIONS)})
                            | {
                                "description": "The writes that settle it: "
                                + "; ".join(f"`{k}` {v}" for k, v in needs_shape.ACTIONS.items())
                            },
                            "kind": {"enum": ["vision", "why", "proposal", "kpi_stale"]},
                            "goal_id": {"type": "string"},
                            "goals": {
                                "type": "array",
                                "description": "kind why: the goals whose proposed Why lines wait on you",
                                "items": {"type": "object"},
                            },
                            "goal_title": {"type": ["string", "null"]},
                            "kpi_id": {"type": "string"},
                            "kpi_name": {"type": ["string", "null"]},
                            "reason": {"type": "string"},
                            "kpis": {
                                "type": "array",
                                "description": "kind kpi_stale: each of the person's measures whose reading is out of "
                                "date, in the one ask: {kpi_id, kpi_name, freshness, reason}",
                                "items": {"type": "object"},
                            },
                            "proposal": {"type": "object"},
                            "task": {
                                "type": "object",
                                "required": ["id"],
                                "properties": {
                                    "id": {"type": "string"},
                                    "title": {"type": "string"},
                                    "status": {"type": "string"},
                                },
                            },
                        },
                    }
                ),
            },
            required=["actor", "items"],
        ),
        "GoalRefreshView": obj({"changed": "a", "suggested": "a", "checked": "i"}),
        "GoalCheckins": obj({"goal_id": "s", "checkins": items(ref("GoalCheckinView"))}),
        "GoalCheckinResult": obj({"checkin": ref("GoalCheckinView")}),
        "GoalKpiResult": obj({"kpi": ref("Kpi")}),
        "GoalProposalList": obj({"proposals": items(ref("GoalProposalView"))}),
        "GoalProposalResult": obj({"proposal": ref("GoalProposalView")}),
    }
)

SCHEMAS["GoalResult"]["properties"]["goal"] = merge(SCHEMAS["Goal"], SCHEMAS["GoalView"])

SCHEMAS["GoalTree"]["properties"]["goals"] = items(merge(SCHEMAS["Goal"], SCHEMAS["GoalTreeRow"]))
