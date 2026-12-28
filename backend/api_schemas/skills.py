# pyright: strict
"""The answers of the Skills routes (backend/skills.py, backend/skill_usage.py; backend/openapi_v2.py gathers them)."""

from typing import Any

from ..api_contract import ref
from ._base import SCHEMAS, items, obj


def nullable(name: str) -> dict[str, Any]:
    """A reference to the schema `name`, or null."""
    return {"oneOf": [ref(name), {"type": "null"}]}


INT_N: dict[str, Any] = {"type": ["integer", "null"]}
TARGET_TYPE: dict[str, Any] = {"type": "string", "enum": ["Bot", "Human"]}
SOURCE: dict[str, Any] = {
    "type": "string",
    "enum": ["directory", "tico"],
    "description": "`directory`: the company's skills directory; `tico`: only a role Tico ships has it",
}
# Uses by how the skill was started (skill_usage.TRIGGERS); null for a skill Tico ships, whose uses are daily counts.
BY_TRIGGER: dict[str, Any] = obj({"model": "i", "person": "i", "nested": "i"}) | {"type": ["object", "null"]}
# A bot or person, named: a name is null when its row is gone (skills._installed_on, _install_view).
ACTOR = obj({"type": TARGET_TYPE, "id": "s", "name": "n"})
TARGET = obj({"target_type": TARGET_TYPE, "target_id": "s"})
# skills._version_view: `files` only where a version is read with them (getSkillVersion). A version Tico's own library
# approved has no approver (backend/skill_library.py).
VERSION = obj(
    {
        "number": "i",
        "sha256": "s",
        "description": "s",
        "approved_at": "s",
        "approved_by_id": "n",
        "files": items(ref("SkillFileText")),
    },
    required=["number", "sha256", "description", "approved_at", "approved_by_id"],
)

SCHEMAS.update(
    {
        "SkillActor": ACTOR,
        "SkillFileText": obj({"path": "s", "content": "s"}),
        "SkillVersion": VERSION,
        "SkillVersionFiles": VERSION | {"required": sorted([*VERSION["required"], "files"])},
        # The list's latest version: only its number, hash and when it was approved (skills._directory_details).
        "SkillLatest": obj({"number": "i", "sha256": "s", "approved_at": "s"}),
        # skills_list: the directory's rows, then each skill Tico ships that the directory does not have (no id).
        "SkillRow": obj(
            {
                "id": "n",
                "name": "s",
                "description": "s",
                "function": "n",
                "source": SOURCE,
                "from_tico": "b",
                "latest": nullable("SkillLatest"),
                "installs_count": "i",
                "on_count": "i",
                "on": items(ref("SkillActor")),
            }
        ),
        "SkillList": obj(
            {
                "skills": items(ref("SkillRow")),
                "functions": items(obj({"function": "s", "count": "i"})),
            }
        ),
        # skills._proposal_view. A not_screened proposal says why and what to do (screen_reason, screen_action).
        "SkillProposal": obj(
            {
                "id": "s",
                "name": "s",
                "status": {"type": "string", "enum": ["pending", "approved", "declined", "withdrawn"]},
                "screen_status": {"type": "string", "enum": ["pending", "screened", "not_screened"]},
                "screen_reason": "n",
                "screen_action": "n",
                "screen_failures": "i",
                "judge_call_id": "n",
                "sha256": "s",
                "description": "s",
                "note": "s",
                # Where it came from (skills.propose): who proposed it, or the address they named.
                "source": obj(
                    {"kind": {"type": "string", "enum": ["bot", "person", "url"]}, "repo_path": "s", "url": "s"},
                    required=[],
                ),
                "base_version": INT_N,
                "version": INT_N,
                "proposed_by": obj({"type": TARGET_TYPE, "id": "s"}),
                "task_id": "n",
                "decided_by_id": "n",
                "decided_at": "n",
                "decline_reason": "n",
                "created_at": "s",
                "updated_at": "s",
            }
        ),
        "SkillProposals": obj({"proposals": items(ref("SkillProposal"))}),
        # propose, decline, withdraw and rescreen answer the proposal as it is now.
        "SkillProposalResult": obj({"proposal": ref("SkillProposal")}),
        "SkillApproved": obj(
            {
                "proposal": ref("SkillProposal"),
                "version": obj({"number": "i", "sha256": "s", "approved_at": "s"}),
            }
        ),
        # skills._screening_view: a not_screened row has a reason and no verdict, risk or summary.
        "SkillScreening": obj(
            {
                "id": "s",
                "sha256": "s",
                "base_version_id": "n",
                "question_set": "s",
                "status": {"type": "string", "enum": ["screened", "not_screened"]},
                "reason": "n",
                "verdict": "n",
                "risk": "n",
                "summary": "n",
                "findings": "a",
                "patterns": "a",
                "judge_call_id": "n",
                "created_at": "s",
            }
        ),
        # skill_proposal: `diff_latest` only when the skill moved on since the version it was based on (`stale`).
        # `can_approve_unscreened`: the server has no model to screen it with, so an owner or admin may approve it with
        # `acknowledged`. False when a model is set up but failed: that screen is still owed.
        "SkillProposalDetail": obj(
            {
                "proposal": ref("SkillProposal"),
                "files": items(ref("SkillFileText")),
                "diff": "s",
                "diff_latest": "s",
                "stale": "b",
                "screening": nullable("SkillScreening"),
                "can_approve_unscreened": "b",
            },
            required=["proposal", "files", "diff", "stale", "screening", "can_approve_unscreened"],
        ),
        # skills._install_view: `desired` is null while the skill has no version to give; `staged` until the target
        # reports it has one.
        "SkillInstallView": obj(
            {
                "id": "s",
                "name": "s",
                "version_policy": {"type": "string", "enum": ["latest", "pinned"]},
                "pinned_version": INT_N,
                "target": ref("SkillActor"),
                "desired": obj({"number": "i", "sha256": "s"}) | {"type": ["object", "null"]},
                "staged": obj({"sha256": "s", "staged_at": "s", "source": "n"}) | {"type": ["object", "null"]},
                "created_at": "s",
                "updated_at": "s",
            }
        ),
        # skills._shipped_view: the roles that ship it and the bots made from them the caller may see; its files only
        # when the directory has no version of it.
        "SkillShipped": obj(
            {
                "roles": items(obj({"template": "s", "name": "s"})),
                "bots": items(ref("SkillActor")),
                "bots_count": "i",
                "files": items(ref("SkillFileText")),
            },
            required=["roles", "bots", "bots_count"],
        ),
        "SkillDetail": obj(
            {
                "skill": obj(
                    {
                        "id": "n",
                        "name": "s",
                        "description": "s",
                        "function": "n",
                        "source": SOURCE,
                        "from_tico": "b",
                        "latest": nullable("SkillVersion"),
                    }
                ),
                "versions": items(ref("SkillVersion")),
                "installs": items(ref("SkillInstallView")),
                "shipped": ref("SkillShipped"),
            },
            required=["skill", "versions", "installs"],
        ),
        # getSkillVersion reads a version with its files.
        "SkillVersionResult": obj({"skill": "s", "version": ref("SkillVersionFiles")}),
        "SkillUninstalled": obj({"id": "s", "deleted": "b"}),
        # skill_usage.targets: who the caller may install for.
        "SkillInstallTargets": obj(
            {
                "admin": "b",
                "me": obj({"type": TARGET_TYPE, "id": "s"}),
                "bots": items(obj({"id": "s", "name": "s"})),
                "people": items(obj({"id": "s", "name": "s"})),
                "teams": items(obj({"id": "s", "name": "s", "targets": items(TARGET)})),
            }
        ),
        # skill_usage.overview: per skill; a skill Tico ships has no trigger or people counts (null, unknown).
        "SkillUsageOverview": obj(
            {
                "days": "i",
                "admin": "b",
                "skills": items(
                    obj(
                        {
                            "name": "s",
                            "uses": "i",
                            "by_trigger": BY_TRIGGER,
                            "people": INT_N,
                            "bots": "i",
                            "last_used_at": "n",
                            "top": items(obj({"type": TARGET_TYPE, "id": "s", "name": "s", "uses": "i"})),
                        }
                    )
                ),
                "popular_elsewhere": {
                    "type": ["array", "null"],
                    "description": "Admins only: the skills bots use most that the directory does not have",
                    "items": obj(
                        {
                            "name": "s",
                            "uses": "i",
                            "bots_count": "i",
                            "bots": items(obj({"type": TARGET_TYPE, "id": "s", "name": "s", "uses": "i"})),
                        }
                    ),
                },
            }
        ),
        # skill_usage.detail, or shipped_detail (`source: tico`, no single uses and no installs) for a skill Tico ships
        # that the directory does not have.
        "SkillUsageDetail": obj(
            {
                "skill": "s",
                "source": {"type": "string", "enum": ["tico"]},
                "days": "i",
                "admin": "b",
                "totals": obj(
                    {"uses": "i", "by_trigger": BY_TRIGGER, "people": INT_N, "bots": "i", "last_used_at": "n"}
                ),
                "actors": items(
                    obj(
                        {
                            "type": TARGET_TYPE,
                            "id": "s",
                            "name": "s",
                            "uses": "i",
                            "by_trigger": BY_TRIGGER,
                            "last_used_at": "n",
                        }
                    )
                ),
                "recent": items(
                    obj(
                        {
                            "actor": ref("SkillActor"),
                            "requested_by": nullable("SkillActor"),
                            "trigger": "s",
                            "source": "s",
                            "used_at": "s",
                            "task_id": "n",
                            "thread_id": "n",
                        }
                    )
                ),
                "installs": items(
                    obj(
                        {
                            "id": "s",
                            "target": ref("SkillActor"),
                            "uses_30d": "i",
                            "coverage": {"type": "string", "enum": ["used", "unused", "unknown"]},
                            "pinned_version": INT_N,
                            "removable": "b",
                        }
                    )
                ),
            },
            required=["skill", "days", "admin", "totals", "actors", "recent", "installs"],
        ),
    }
)
