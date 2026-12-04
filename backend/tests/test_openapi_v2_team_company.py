"""The answers the web app's team and company queries read declare (backend/api_schemas/strategy.py, rules.py,
bots.py, team_chart.py, goals.py), checked against what the routes return: each route the typed web client calls
(web/src/features/team, company) answers its declared shape, and every field those pages read is named in it."""

import pytest

from backend import goals, strategy
from backend.api_schemas.strategy import SECTION_KEYS
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.openapi_v2 import conforms, undeclared
from backend.tests.helpers.org_rules import org, rule


@pytest.fixture
def document(api):
    return api.get("/api/v2/openapi.json", headers=headers()).json()


def declares(schema, path, document):
    """Whether the schema names every step of `path` (`$.a[0].b`), whatever the answer holds: following $ref, array
    items, anyOf/oneOf branches and an object's additionalProperties. An empty list in the answer cannot hide an
    undeclared field read under it."""
    import re

    def resolve(s):
        while "$ref" in s:
            s = document["components"]["schemas"][s["$ref"].rsplit("/", 1)[1]]
        return s

    def step(s, token):
        s = resolve(s)
        found = []
        for branch in s.get("anyOf", []) + s.get("oneOf", []):
            found += step(branch, token)
        if token == "[]":
            if "items" in s:
                found.append(s["items"])
        elif token in s.get("properties", {}):
            found.append(s["properties"][token])
        elif isinstance(s.get("additionalProperties"), dict):
            found.append(s["additionalProperties"])
        return found

    tokens = re.findall(r"\.(\w+)|\[-?\d+\]", path)
    level = [schema]
    for name in tokens:
        level = [n for s in level for n in step(s, name or "[]")]
        if not level:
            return False
    return True


@pytest.fixture
def call(api, document):
    by_id = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}

    def check(operation, method, path, reads, who="ana-test", **kw):
        """The answer conforms to its schema, and none of `reads` (the paths the web reads, `$.a[0].b`) sits under a
        field the schema leaves undeclared: an undeclared parent counts as a miss for each field read under it."""
        response = getattr(api, method)(path, headers=headers(who), **kw)
        assert response.status_code == 200, (operation, path, response.text[:400])
        schema = by_id[operation]["responses"]["200"]["content"]["application/json"]["schema"]
        answer = response.json()
        unnamed = [r for r in reads if not declares(schema, r, document)]
        assert unnamed == [], (operation, unnamed)
        problem = conforms(answer, schema, document)
        assert problem is None, (operation, problem, response.text[:400])
        loose = undeclared(answer, schema, document)
        missed = [r for r in reads if any(r == u or r.startswith(u + ".") or r.startswith(u + "[") for u in loose)]
        assert missed == [], (operation, missed)
        return answer

    return check


def schema_of(document, name):
    return document["components"]["schemas"][name]


def test_the_strategy_answers_declare_what_the_strategy_page_reads(api, call):
    put = api.put("/api/v2/strategy/draft", json={"revision": 0, "vision": "Run companies"}, headers=headers())
    assert put.status_code == 200, put.text
    bet = api.post(
        "/api/v2/strategy/bets", json={"statement": "Teams go autonomous", "status": "active"}, headers=headers()
    )
    assert bet.status_code == 200, bet.text
    shown = call(
        "getStrategy",
        "get",
        "/api/v2/strategy",
        [
            "$.current.n",
            "$.current.vision",
            "$.current.sections.serve",
            "$.current.sections.extra",
            "$.current.published_at",
            "$.current.published_by",
            "$.bets[0].id",
            "$.bets[0].statement",
            "$.bets[0].why",
            "$.bets[0].status",
            "$.bets[0].rank",
            "$.label",
            "$.may_edit",
            "$.goals_by_bet",
            "$.health_by_bet",
        ],
    )
    assert shown["bets"] and shown["current"]["n"] >= 1
    listed = call(
        "listStrategyVersions",
        "get",
        "/api/v2/strategy/versions?limit=50",
        ["$[0].n", "$[0].note", "$[0].published_at", "$[0].published_by"],
    )
    newest = listed[0]["n"]
    one = call(
        "getStrategyVersion",
        "get",
        f"/api/v2/strategy/versions/{newest}",
        ["$.n", "$.vision", "$.sections", "$.published_at", "$.bets[0].statement", "$.bets[0].status"],
    )
    assert one["bets"][0]["statement"] == "Teams go autonomous"


def test_the_sections_declared_are_the_fixed_ones():
    """A section the server adds to strategy.FIXED is declared too, so the page can read it typed."""
    assert SECTION_KEYS == strategy.FIXED_KEYS


def test_rule_links_declare_each_link(call):
    links = call(
        "listRuleLinks",
        "get",
        "/api/v2/rule-links",
        ["$.links[0].id", "$.links[0].name", "$.links[0].mode", "$.links[0].counts", "$.links[-1].counts"],
    )
    modes = {link["mode"] for link in links["links"]}
    assert "not_covered" in modes and modes <= {"enforced", "informed", "not_covered"}


def test_a_proposal_kind_is_any_the_server_files(document):
    """Every kind backend/goals.py files (brand_draft among them, which Brand reads) is in the contract's list."""
    kind = schema_of(document, "GoalProposalView")["properties"]["kind"]
    assert sorted(kind["enum"]) == sorted([*goals.PROPOSALS, "recovery"])  # retired, still on older rows


def test_an_agent_page_reads_declared_answers(api, call):
    org(api)
    source = post(api, "rule-sources", {"name": "Acme Tax Office", "kind": "government"})["source"]["id"]
    rule(
        api,
        {"kind": "external", "text": "Keep receipts for seven years.", "who": {"bots": ["ops"]}, "source_id": source},
    )
    rule(api, {"kind": "internal", "text": "Answer within a day.", "who": {"bots": ["ops"]}})
    detail = call("getBot", "get", "/api/v2/bots/ops", ["$.revision", "$.compact_at", "$.status", "$.cant_run"])
    assert isinstance(detail["revision"], int)
    call("getBotPauseState", "get", "/api/v2/bots/ops/pause-state", ["$.state", "$.revision", "$.can_control"])
    rules = call(
        "getBotRules",
        "get",
        "/api/v2/bots/ops/rules",
        [
            "$.settings[0].text",
            "$.internal.rules[0].source",
            "$.internal.next_cursor",
            "$.external.rules[0].id",
            "$.external.rules[0].text",
            "$.external.rules[0].source.name",
            "$.external.rules[0].due[0].due_on",
        ],
    )
    outside = {"id": source, "name": "Acme Tax Office", "kind": "government"}
    assert [r["source"] for r in rules["external"]["rules"]] == [outside]
    assert None in [r["source"] for r in rules["internal"]["rules"]]
    models = call(
        "listModels",
        "get",
        "/api/v2/models",
        [
            "$.models[0].id",
            "$.models[0].label",
            "$.models[0].provider",
            "$.models[0].harnesses",
            "$.models[0].efforts",
            "$.models[0].default_effort",
            "$.models[0].deprecated",
            "$.models[0].compact_default",
            "$.harnesses[0].id",
            "$.harnesses[0].name",
            "$.harnesses[0].offered",
            "$.harnesses[0].capabilities",
            "$.enabled_providers",
            "$.default.runtime",
            "$.default.model",
        ],
    )
    assert models["models"] and models["harnesses"]


def test_a_person_edit_answers_their_profile(call):
    edited = call(
        "updatePerson", "post", "/api/v2/humans/ben", ["$.id", "$.name", "$.title"], json={"title": "Head of Ops"}
    )
    assert edited["title"] == "Head of Ops"


def test_an_added_cloud_agent_names_its_slug(document):
    """The Add teammate action opens the new agent's page by `slug` (web/src/features/team/actions.ts), which
    backend/cloud_agents.py _add_bot answers beside `bot`."""
    added = schema_of(document, "CloudAgentAdded")
    assert "slug" in added["properties"] and "slug" in added["required"]
