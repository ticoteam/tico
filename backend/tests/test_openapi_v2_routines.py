"""The answers the web app's Routines, Rules, Updates and Texts read declare (backend/api_schemas/rules.py, health.py,
triggers.py, updates.py, inbound.py), checked against what the routes return: each route the typed web client calls
(web/src/features/routines, threads) answers its declared shape."""

import pytest

from backend import updates
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import as_member, headers
from backend.tests.helpers.automation_runs import EVENT, make
from backend.tests.helpers.inbound import no_live_inbound, page, seed  # noqa: F401  (autouse: no live HQ)
from backend.tests.helpers.openapi_v2 import conforms
from backend.tests.helpers.org_rules import org
from backend.tests.helpers.triggers import hook


@pytest.fixture
def call(api):
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    by_id = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}

    def check(operation, method, path, who="ana-test", **kw):
        response = getattr(api, method)(path, headers=headers(who), **kw)
        assert response.status_code == 200, (operation, path, response.text[:400])
        schema = by_id[operation]["responses"]["200"]["content"]["application/json"]["schema"]
        problem = conforms(response.json(), schema, document)
        assert problem is None, (operation, problem, response.text[:400])
        return response.json()

    return check


def test_the_rules_answers_match_the_live_ones(api, call):
    org(api)
    made = call(
        "addRule",
        "post",
        "/api/v2/rules",
        json={"kind": "internal", "text": "Ops answers in a day.", "who": {"bots": ["ops"]}},
    )
    rid = made["id"]
    call("listRules", "get", "/api/v2/rules", params={"status": "active", "limit": "100"})
    updated = call(
        "updateRule",
        "post",
        f"/api/v2/rules/{rid}",
        json={"version": made["version"], "text": "Ops answers within a day."},
    )
    due = call(
        "addRuleDue",
        "post",
        f"/api/v2/rules/{rid}/due",
        json={"first_due": "2026-01-15", "repeats": "monthly", "owner": "ops"},
    )
    call("listRuleDue", "get", "/api/v2/rules/due", params={"next": "3660d"})
    detail = call("getRuleDue", "get", f"/api/v2/rule-due/{due['id']}")
    assert detail["open_days"] and detail["replaced_by"] is None  # January's day is open; nothing replaced it yet
    call("markRuleDueSatisfied", "post", f"/api/v2/rule-due/{due['id']}/satisfied", json={"due_on": due["due_on"]})
    edited = call("updateRuleDue", "post", f"/api/v2/rule-due/{due['id']}", json={"repeats": "weekly"})
    call("getRulesCounts", "get", "/api/v2/rules/counts")
    call("getRuleHistory", "get", f"/api/v2/rules/{rid}/history")
    call("listRuleHolds", "get", "/api/v2/rule-holds")
    call("getRuleGroups", "get", "/api/v2/rule-groups")
    source = call("addRuleSource", "post", "/api/v2/rule-sources", json={"name": "Acme Bank", "kind": "vendor"})
    assert source["source"]["name"] == "Acme Bank"
    call("listRuleSources", "get", "/api/v2/rule-sources", params={"limit": "200"})
    warn = call(
        "addRule",
        "post",
        "/api/v2/rules",
        json={"kind": "internal", "text": "Ask before a refund.", "who": {"bots": ["ops"]}, "if_broken": "warn"},
    )
    call("listRuleBreaks", "get", f"/api/v2/rules/{warn['id']}/breaks")
    call("removeRuleDue", "post", f"/api/v2/rule-due/{edited['id']}/remove", json={})
    retired = call("retireRule", "post", f"/api/v2/rules/{rid}/retire", json={"version": updated["version"]})
    assert retired["rule"]["status"] == "retired"


def test_the_stage_rule_answers_match_the_live_ones(api, call):
    org(api)
    as_member(api, "ben@acme.example")
    with api.app.state.store.transaction() as c:
        X.pipeline(c, "eng", "Engineering", stages=({"name": "Build"},), manager="human:ben")
    rule = {
        "name": "Quiet",
        "pipeline": "eng",
        "event": "timer",
        "timer": {"kind": "quiet", "hours": 6},
        "then": "tell_manager",
    }
    made = call("addStageRule", "post", "/api/v2/stage-rules", json=rule)
    call("listStageRules", "get", "/api/v2/stage-rules")
    call("listStageRules", "get", "/api/v2/stage-rules", params={"status": "suggested"})
    edited = call(
        "editStageRule",
        "post",
        f"/api/v2/stage-rules/{made['id']}",
        json={**rule, "revision": made["revision"], "name": "Quiet tasks"},
    )
    call("retireStageRule", "post", f"/api/v2/stage-rules/{edited['id']}/retire", json={"revision": edited["revision"]})


def test_the_webhook_answers_match_the_live_ones(api, call):
    made = call("createTrigger", "post", "/api/v2/triggers", json={"name": "Shop"})
    assert made["trigger"]["url"] and made["trigger"]["replayed"] is False
    call("listTriggers", "get", "/api/v2/triggers")
    call("updateTrigger", "post", "/api/v2/triggers/shop", json={"name": "Shop orders"})
    signed = call("signTrigger", "post", "/api/v2/triggers/shop/signing", json={"preset": "hmac"})
    assert signed["trigger"]["signing_secret"]
    call("signTrigger", "post", "/api/v2/triggers/shop/signing", json={"off": True})
    address = call("rotateTrigger", "post", "/api/v2/triggers/shop/rotate", json={})["trigger"]["url"]
    sent = hook(api, address, headers={"Idempotency-Key": "d1"})
    assert sent.status_code == 202, sent.text
    listed = call("listTriggerDeliveries", "get", "/api/v2/triggers/shop/deliveries")["deliveries"]
    call("getTriggerDelivery", "get", f"/api/v2/triggers/shop/deliveries/{listed[0]['delivery']}")
    call("deleteTrigger", "post", "/api/v2/triggers/shop/delete", json={})


def test_the_maintenance_and_system_job_answers_match_the_live_ones(api, call):
    call("getMaintenance", "get", "/api/v2/maintenance")
    call("saveMaintenance", "patch", "/api/v2/maintenance", json={"paused": True})
    started = call("runMaintenance", "post", "/api/v2/maintenance/run", json={"step": "learn"})
    assert started["started"] is True and started["run"]["step"] == "learn"
    call("listMaintenanceRuns", "get", "/api/v2/maintenance/runs", params={"limit": "10"})
    jobs = call("listSystemRoutines", "get", "/api/v2/system-routines")["jobs"]
    assert jobs


def test_an_update_and_a_text_answer_their_declared_shapes(api, call):
    with api.app.state.store.transaction() as c:
        # a daily: on a Friday an update with no kind is the week in review, which needs slides
        uid = updates.post(c, H.resolve_bot(c, "ops")["id"], "- Planned the launch", kind="daily", day=updates.today())[
            "id"
        ]
    listed = call("listUpdates", "get", "/api/v2/updates")
    assert [u["id"] for u in listed["updates"]] == [uid]
    call("getUpdate", "get", f"/api/v2/updates/{uid}")
    call("markUpdatesRead", "post", "/api/v2/updates/read", json={"ids": [uid], "read": True})
    call("markUpdatesRead", "post", "/api/v2/updates/read", json={"all": True})

    seed(api).ingest(page())
    texts = call("listInboundMessages", "get", "/api/v2/inbound/messages")["messages"]
    assert isinstance(texts[0]["received_at"], float)  # epoch seconds, as the web's Texts read it
    call("readInboundMessage", "get", "/api/v2/inbound/messages/ses:msg:ibx_b")


def test_a_sample_its_filters_drop_answers_no_run(api, call):
    """Run now with a sample its filters refuse makes no run: `run` is null and `dropped` says why (the page's Test)."""
    aid = make(
        api,
        [{"id": "n", "type": "action", "do": "wake_bot", "args": {"bot": "ops"}}],
        trigger={**EVENT, "filters": [{"field": "mail.from", "op": "contains", "value": "acme.example"}]},
    )
    out = call(
        "runAutomation", "post", f"/api/v2/automations/{aid}/run", json={"input": {"mail": {"from": "x@other.example"}}}
    )
    assert out == {"run": None, "dropped": True}
