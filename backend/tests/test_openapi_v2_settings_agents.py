"""The answers the web app's Settings queries read on model plans, models and agents (backend/api_schemas/
model_subscriptions.py and bots.py), checked against what the routes return: each route the typed web client calls
(web/src/features/settings/queries.ts) answers its declared shape, and every field it returns is declared, except
under the parts a schema leaves open on purpose (`open`)."""

import re

import pytest

from backend.tests.helpers.api import get, headers, post, restrict, runner
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.model_subscriptions import add, machine, pick
from backend.tests.helpers.openapi_v2 import conforms, undeclared


@pytest.fixture
def call(api):
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    by_id = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}
    sent = iter(range(1000))

    def check(operation, method, path, who="ana-test", reads=(), open=(), **kw):
        """`reads`: fields the web reads (a path with [] for any item); `open`: parts left open objects, whose own
        fields are not declared."""
        response = getattr(api, method)(
            path, headers=headers(who) | {"Idempotency-Key": f"settings-{next(sent)}"}, **kw
        )
        assert response.status_code == 200, (operation, path, response.text[:400])
        schema = by_id[operation]["responses"]["200"]["content"]["application/json"]["schema"]
        problem = conforms(response.json(), schema, document)
        assert problem is None, (operation, problem, response.text[:400])
        loose = {re.sub(r"\[\d+\]", "[]", f) for f in undeclared(response.json(), schema, document)}
        loose = {f for f in loose if not any(f.startswith(o + ".") for o in open)}
        assert sorted(loose) == [], (operation, sorted(loose))
        for read in reads:  # each read is a declared field, not one inside an open part
            assert not any(read.startswith(o + ".") for o in open), (operation, read)
        return response.json()

    return check


def test_the_plans_list_its_agents_and_exits_answer_their_declared_shape(api, call):
    """A plan an agent is paid by lists that agent; a personal plan lists its pool's exit."""
    setup(api)
    computer = runner(api, label="Office Mac")["runner_id"]
    machine(api, bot="ops")
    plan = add(api)
    pick(api, "ops", "claude", plan["id"])
    listed = call(
        "listModelSubscriptions",
        "get",
        "/api/v2/model-subscriptions",
        reads=["$.subscriptions[].usage.resets_at", "$.subscriptions[].agents[].id", "$.plan_exits[].person_id"],
    )
    (shown,) = listed["subscriptions"]
    assert [a["id"] for a in shown["agents"]] == ["ops"] and listed["plan_exits"][0]["person_id"] == "ana"
    assert shown["usage_refresh"] is None and "place" in shown and "in_use_on" in shown
    exit_ = call("getPlanExit", "get", "/api/v2/model-subscriptions/plan-exits/ana")
    assert exit_["can_change"] is True and exit_["computers"]
    call("setPlanExit", "put", "/api/v2/model-subscriptions/plan-exits/ana", json={"runner_id": computer})


def test_adding_changing_and_removing_a_plan_answer_their_declared_shape(api, call):
    """The single plan an add or a change answers carries no listing fields (place, agents, in use on)."""
    setup(api)
    added = call(
        "addModelSubscription",
        "post",
        "/api/v2/model-subscriptions",
        json={"kind": "anthropic_key", "secret": "sk-ant-api03-" + "k" * 40, "name": "Work key"},
    )
    sid = added["id"]
    assert added["name"] == "Work key" and "in_use_on" not in added
    renamed = call("changeModelSubscription", "post", f"/api/v2/model-subscriptions/{sid}", json={"name": "Team key"})
    assert renamed["name"] == "Team key"
    gone = call("removeModelSubscription", "delete", f"/api/v2/model-subscriptions/{sid}?confirm=1")
    assert gone["deleted"] is True and gone["id"] == sid


def test_the_models_catalogue_answers_its_declared_shape(api, call):
    """Every harness capability, model field and Gateway tier is declared."""
    models = call(
        "listModels",
        "get",
        "/api/v2/models",
        reads=[
            "$.models[].context_tokens",
            "$.models[].efforts",
            "$.harnesses[].offered",
            "$.harnesses[].external",
            "$.default.model",
        ],
    )
    assert models["models"] and models["harnesses"] and models["gateway"]["tiers"]


def test_the_agents_list_with_retired_ones_and_an_agents_access_answer_their_declared_shape(api, call):
    """Settings lists retired agents too, with who may bring one back. A bot Cara may only see has no id."""
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='archived' WHERE id='ops'")
        restrict(c, "finance", see={"everyone": True}, read={"people": ["ana"]}, write={"people": ["ana"]})
    # What the bot pages read of a bot's activity and profile is left open here.
    rest = ["$[].status", "$[].assignment", "$[].agent", "$[].wake", "$[].profile", "$[].session", "$[].fallback"]
    reads = ["$[].id", "$[].slug", "$[].display_name", "$[].state", "$[].owner_id", "$[].bot_owners[].name"]
    bots = call("listBots", "get", "/api/v2/bots?include_archived=1", reads=reads, open=rest)
    assert any(b["state"] == "archived" and b["bot_owners"] for b in bots)
    seen = call("listBots", "get", "/api/v2/bots?include_archived=1", who="cara-test", open=rest)
    assert any(b["slug"] == "finance" and "id" not in b for b in seen)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE id='ops'")
    post(api, "groups", {"name": "Desk", "add": {"bots": ["ops"]}})
    access = call(
        "getBotAccess",
        "get",
        "/api/v2/bots/ops/access",
        reads=["$.revision", "$.teams[].name", "$.see.everyone", "$.write.bots"],
    )
    assert "Desk" in [t["name"] for t in access["teams"]]
    change = {level: access[level] for level in ("see", "read", "write")}
    change["read"] = {**change["read"], "everyone": not change["read"]["everyone"]}
    call("setBotAccess", "put", "/api/v2/bots/ops/access", json={**change, "revision": access["revision"]})


def test_an_agents_task_model_answers_its_declared_shape(api, call):
    """With a task model the answer says whether the bot's computer can run it; cleared, it is null."""
    revision = get(api, "bots/ops")["revision"]
    saved = call(
        "setBotTaskModel",
        "post",
        "/api/v2/bots/ops/task-model",
        json={"task_model": {"model": "claude-haiku-5-5"}, "expected_revision": revision},
    )
    assert saved["task_model"]["model"] == "claude-haiku-5-5" and "can_run" in saved["readiness"]
    cleared = call(
        "setBotTaskModel",
        "post",
        "/api/v2/bots/ops/task-model",
        json={"task_model": None, "expected_revision": saved["revision"]},
    )
    assert cleared["task_model"] is None and cleared["readiness"] is None
