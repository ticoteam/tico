"""The answers the web app's Skills queries read (backend/api_schemas/skills.py), checked against what the routes
return: each skills route the typed web client calls (web/src/features/library/queries.ts) answers its declared shape,
with no field the schema never names. Ana owns the company, Ben is an admin, Cara is a member."""

import pytest

from backend import bot_settings as BS
from backend.store import H
from backend.tests.helpers.agent_ops_parity import bot_id
from backend.tests.helpers.api import headers
from backend.tests.helpers.openapi_v2 import conforms, undeclared
from backend.tests.helpers.skill_usage import use
from backend.tests.helpers.skills import NEWER, bundle, proposal, publish, screen

SHIPPED = "answer-a-customer"  # templates/catalog/_shared/.claude/skills: a skill Tico ships with its roles


@pytest.fixture
def call(api):
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    by_id = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}

    def check(operation, method, path, who="ben-test", status=200, **kw):
        response = getattr(api, method)(path, headers=headers(who), **kw)
        assert response.status_code == status, (operation, path, response.text[:400])
        content = by_id[operation]["responses"]["200"].get("content")
        assert content, (operation, "declares no answer")
        schema = content["application/json"]["schema"]
        problem = conforms(response.json(), schema, document)
        assert problem is None, (operation, problem, response.text[:400])
        extra = undeclared(response.json(), schema, document)
        assert extra == [], (operation, extra)
        return response.json()

    return check


def test_a_proposal_answers_its_shape_through_screening_approval_and_a_stale_base(api, call):
    made = call(
        "proposeSkill",
        "post",
        "/api/v2/skills/proposals",
        who="cara-test",
        status=201,
        json={"name": "triage", "files": bundle(), "note": "For the inbox"},
    )["proposal"]
    assert made["status"] == "pending" and made["base_version"] is None and made["version"] is None
    detail = call("getSkillProposal", "get", f"/api/v2/skills/proposals/{made['id']}")
    assert detail["screening"] is None and detail["stale"] is False and "diff_latest" not in detail
    # A screen that failed says why on the proposal, and its screening row has no verdict.
    screen(api, made["id"], status="not_screened")
    failed = call("getSkillProposal", "get", f"/api/v2/skills/proposals/{made['id']}")
    assert failed["proposal"]["screen_reason"] == "error" and failed["screening"]["verdict"] is None
    again = call("rescreenSkillProposal", "post", f"/api/v2/skills/proposals/{made['id']}/rescreen", json={})
    assert again["proposal"]["screen_status"] == "pending"
    screen(api, made["id"])
    approved = call(
        "approveSkillProposal", "post", f"/api/v2/skills/proposals/{made['id']}/approve", json={"acknowledged": False}
    )
    assert approved["proposal"]["status"] == "approved" and approved["version"]["number"] == 1
    listed = call("listSkillProposals", "get", "/api/v2/skills/proposals", params={"status": "all"})
    assert [p["decided_by_id"] for p in listed["proposals"]] == ["ben"]
    # Two proposals on version 1; once one is approved, the other's base is stale and it has a diff against the latest.
    first = proposal(api, bundle(NEWER), token="cara-test", base_version=1)
    second = proposal(api, bundle(NEWER + "\nAnd archive the rest.\n"), token="ana-test", base_version=1)
    screen(api, first["id"])
    call("approveSkillProposal", "post", f"/api/v2/skills/proposals/{first['id']}/approve", json={})
    stale = call("getSkillProposal", "get", f"/api/v2/skills/proposals/{second['id']}")
    assert stale["stale"] is True and stale["diff_latest"] and stale["proposal"]["base_version"] == 1
    declined = call(
        "declineSkillProposal", "post", f"/api/v2/skills/proposals/{second['id']}/decline", json={"reason": "Later"}
    )
    assert declined["proposal"]["decline_reason"] == "Later"
    third = proposal(api, bundle(NEWER + "\nThird.\n"), token="cara-test", base_version=2)
    gone = call(
        "withdrawSkillProposal", "post", f"/api/v2/skills/proposals/{third['id']}/withdraw", who="cara-test", json={}
    )
    assert gone["proposal"]["status"] == "withdrawn"


def test_the_list_a_skill_its_version_and_its_installs_answer_their_shapes(api, call):
    publish(api)
    ops = bot_id(api, "ops")
    with api.app.state.store.transaction() as c:
        BS.update(c, ops, {"template": "support-owner"})
    installed = api.post(
        "/api/v2/skills/triage/installs",
        json={"target_type": "Human", "target_id": "cara", "version_policy": "pinned", "pinned_version": 1},
        headers=headers("ben-test"),
    ).json()
    listed = call("listSkills", "get", "/api/v2/skills")
    rows = {r["name"]: r for r in listed["skills"]}
    assert rows["triage"]["source"] == "directory" and rows["triage"]["latest"]["number"] == 1
    assert rows["triage"]["on"][0]["id"] == "cara"
    assert rows[SHIPPED]["id"] is None and rows[SHIPPED]["latest"] is None and rows[SHIPPED]["on"][0]["id"] == ops
    shown = call("getSkill", "get", "/api/v2/skills/triage")
    assert shown["installs"][0]["pinned_version"] == 1 and shown["installs"][0]["staged"] is None
    assert shown["skill"]["latest"]["approved_by_id"] == "ben" and "shipped" not in shown
    shipped = call("getSkill", "get", f"/api/v2/skills/{SHIPPED}")
    assert shipped["skill"]["latest"] is None and shipped["shipped"]["files"][0]["path"] == "SKILL.md"
    version = call("getSkillVersion", "get", "/api/v2/skills/triage/versions/1")
    assert version["version"]["files"][0]["path"] == "SKILL.md"
    gone = call("uninstallSkill", "delete", f"/api/v2/skills/installs/{installed['id']}")
    assert gone == {"id": installed["id"], "deleted": True}


def test_usage_and_install_targets_answer_their_shapes(api, call):
    publish(api)
    api.post(
        "/api/v2/skills/triage/installs",
        json={"target_type": "Human", "target_id": "cara", "version_policy": "latest"},
        headers=headers("ben-test"),
    )
    use(api, ("Human", "cara"), trigger="person", requested_by="cara")
    ops = bot_id(api, "ops")
    with api.app.state.store.transaction() as c:
        BS.update(c, ops, {"template": "support-owner"})
        c.execute(
            "INSERT INTO unlisted_skill_usage_dailies (used_on, name, bot_id, uses_count) VALUES (?,?,?,?)",
            (H.now()[:10], SHIPPED, ops, 4),
        )
    usage = call("listSkillUsage", "get", "/api/v2/skills/usage", params={"days": 7})
    rows = {r["name"]: r for r in usage["skills"]}
    assert rows["triage"]["by_trigger"]["person"] == 1 and rows[SHIPPED]["by_trigger"] is None
    assert isinstance(usage["popular_elsewhere"], list)
    member = call("listSkillUsage", "get", "/api/v2/skills/usage", who="cara-test")
    assert member["popular_elsewhere"] is None
    detail = call("getSkillUsage", "get", "/api/v2/skills/triage/usage", params={"days": 30})
    assert detail["recent"][0]["requested_by"]["id"] == "cara" and detail["installs"][0]["coverage"] == "used"
    tico = call("getSkillUsage", "get", f"/api/v2/skills/{SHIPPED}/usage", params={"days": 30})
    assert tico["source"] == "tico" and tico["totals"]["people"] is None and tico["installs"] == []
    targets = call("listSkillInstallTargets", "get", "/api/v2/skills/install-targets", params={"skill": SHIPPED})
    assert targets["me"] == {"type": "Human", "id": "ben"} and ops not in [b["id"] for b in targets["bots"]]
