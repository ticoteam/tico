"""Every route the app answers is a TicoRoute (backend/api_routing.py), and a route module built on its `router()`
reads its own app's store and services (backend/deps.py), never one captured when the module was imported.
backend/report_order.py is the first such module."""

import contextlib
import json
from collections.abc import AsyncIterable
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from pydantic import BaseModel

from backend import api_routing, openapi_v2, report_order, shared_reads
from backend.api_contract import api_v2
from backend.tests.helpers.api import get, headers, post, put, setup_attempt
from backend.tests.helpers.org_chart import revision, roster

ORDER = "/api/v2/org/order/{manager}"


def test_every_api_route_is_a_tico_route(api):
    plain = [
        (route.path, sorted(route.methods))
        for route in api.app.routes
        if isinstance(route, APIRoute) and not isinstance(route, api_routing.TicoRoute)
    ]
    assert plain == []
    assert api.app.router.route_class is api_routing.TicoRoute
    # No lazy `app.include_router` entry: its routes would be missing from every reader of `app.routes`.
    assert [r for r in api.app.routes if type(r).__name__ == "_IncludedRouter"] == []


def test_a_router_makes_tico_routes_and_refuses_any_other_route_class():
    made = api_routing.router(prefix="/x", tags=["X"])
    assert isinstance(made, APIRouter) and made.route_class is api_routing.TicoRoute and made.prefix == "/x"

    class Narrower(api_routing.TicoRoute):
        pass

    assert api_routing.router(route_class=Narrower).route_class is Narrower
    with pytest.raises(TypeError, match="TicoRoute"):
        api_routing.router(route_class=APIRoute)
    plain = APIRouter()
    plain.get("/x")(lambda: {})
    with pytest.raises(TypeError, match="TicoRoute"):
        api_routing.include(FastAPI(), plain)


def test_a_router_route_answers_like_any_app_route_on_any_app():
    """orjson, `route.endpoint` the handler itself, and storage's `attempt_id` named `run_id` on the wire."""
    from fastapi.testclient import TestClient

    made = api_routing.router()

    @made.get("/api/v2/jobs")
    def jobs():
        return {"attempt_id": "a1", "at": float("nan")}

    app = FastAPI()
    api_routing.include(app, made)
    route = next(r for r in app.routes if getattr(r, "path", "") == "/api/v2/jobs")
    assert isinstance(route, api_routing.TicoRoute) and route.endpoint is jobs and route is not made.routes[0]
    with TestClient(app) as client:
        answer = client.get("/api/v2/jobs")
    assert answer.status_code == 200 and answer.content == b'{"run_id":"a1","at":null}'


class Item(BaseModel):
    name: str


def test_a_typed_stream_keeps_its_item_type_through_include():
    """A route left at FastAPI's defaults keeps them: its stream items are validated (an extra field dropped) and
    documented, as when the route is declared on the app itself."""
    from fastapi.testclient import TestClient

    made = api_routing.router()

    @made.get("/api/v2/items")
    async def items() -> AsyncIterable[Item]:
        yield {"name": "a", "secret": "kept out"}  # pyright: ignore[reportReturnType]

    app = FastAPI()
    api_routing.include(app, made)
    route = next(r for r in app.routes if getattr(r, "path", "") == "/api/v2/items")
    assert route.stream_item_type is Item
    with TestClient(app) as client:
        body = client.get("/api/v2/items").text
    assert "secret" not in body and '"name":"a"' in body.replace(" ", "")
    assert "Item" in json.dumps(app.openapi()["paths"]["/api/v2/items"])


def stable_router(operation="getThing"):
    made = api_routing.router()

    @made.get("/api/v2/things", **api_v2("Team chart", operation, "Things"))
    def things():
        return {}

    return made


def test_include_refuses_a_stable_operation_twice_and_installs_nothing_partly(api):
    routes = list(api.app.routes)
    api_routing.include(api.app, stable_router())
    added = len(api.app.routes)
    for again in (stable_router(), stable_router("getOtherThing")):  # the same router; the same path and method
        with pytest.raises(ValueError, match="declared twice"):
            api_routing.include(api.app, again)
    same_id = api_routing.router()
    same_id.get("/api/v2/other-things", **api_v2("Team chart", "getThing", "Things"))(lambda: {})
    with pytest.raises(ValueError, match="getThing"):
        api_routing.include(api.app, same_id)
    # A router whose last route is not a TicoRoute adds none of its routes.
    mixed = stable_router("getMixed")
    mixed.routes.append(APIRoute("/api/v2/plain", lambda: {}))
    with pytest.raises(TypeError, match="TicoRoute"):
        api_routing.include(api.app, mixed)
    assert len(api.app.routes) == added == len(routes) + 1
    # Unrelated stable reads still answer, and the late route is a stable path with display names.
    assert get(api, "org/order/assistant")["manager"] == "assistant"
    assert openapi_v2.stable_path(api.app).fullmatch("/api/v2/things")


def test_include_sees_routes_added_moved_or_removed_between_includes():
    """include keeps the keys it read between calls; a route added by hand, moved or removed is still counted right."""
    app = FastAPI()
    api_routing.include(app, stable_router())
    app.get("/api/v2/direct", **api_v2("Team chart", "getDirect", "Direct"))(lambda: {})  # not through include
    clash = api_routing.router()
    clash.get("/api/v2/direct-too", **api_v2("Team chart", "getDirect", "Direct"))(lambda: {})
    with pytest.raises(ValueError, match="getDirect"):
        api_routing.include(app, clash)
    app.router.routes.insert(0, app.router.routes.pop())  # the last route moved first, as some tests do
    with pytest.raises(ValueError, match="declared twice"):
        api_routing.include(app, stable_router())
    app.router.routes.remove(next(r for r in app.routes if getattr(r, "path", None) == "/api/v2/things"))
    api_routing.include(app, stable_router())  # its keys went with it
    assert [getattr(r, "path", None) for r in app.routes].count("/api/v2/things") == 1


def test_include_sees_an_earlier_route_replaced_in_place():
    """Same length, same last route: the replaced route's keys go, its replacement's count."""
    app, elsewhere = FastAPI(), FastAPI()
    app.get("/api/v2/removed", **api_v2("Team chart", "getRemoved", "Removed"))(lambda: {})
    api_routing.include(app, stable_router())
    elsewhere.get("/api/v2/direct", **api_v2("Team chart", "getDirect", "Direct"))(lambda: {})
    at = next(i for i, r in enumerate(app.routes) if getattr(r, "path", None) == "/api/v2/removed")
    app.router.routes[at] = elsewhere.routes[-1]
    clash = api_routing.router()
    clash.get("/api/v2/direct-too", **api_v2("Team chart", "getDirect", "Direct"))(lambda: {})
    with pytest.raises(ValueError, match="getDirect"):
        api_routing.include(app, clash)
    back = api_routing.router()
    back.get("/api/v2/removed", **api_v2("Team chart", "getRemoved", "Removed"))(lambda: {})
    api_routing.include(app, back)  # its keys went with the route it replaced


def test_a_late_include_renews_the_stable_paths(api):
    assert not openapi_v2.stable_path(api.app).fullmatch("/api/v2/things")  # built and kept on first use
    api_routing.include(api.app, stable_router())
    assert openapi_v2.stable_path(api.app).fullmatch("/api/v2/things")


def test_a_router_with_lifecycle_hooks_is_refused():
    async def start():
        pass

    @contextlib.asynccontextmanager
    async def life(app):
        yield

    for hooks in ({"on_startup": [start]}, {"on_shutdown": [start]}, {"lifespan": life}):
        with pytest.raises(TypeError, match="lifespan"):
            api_routing.router(**hooks)
    made = api_routing.router()
    made.add_event_handler("startup", start)
    with pytest.raises(TypeError, match="lifespan"):
        api_routing.include(FastAPI(), made)


def test_a_route_on_an_app_with_no_store_answers():
    from fastapi.testclient import TestClient

    made = api_routing.router()
    made.get("/api/v2/plain")(lambda: {"attempt_id": "a1"})
    app = FastAPI()
    api_routing.include(app, made)
    with TestClient(app) as client:
        assert client.get("/api/v2/plain").json() == {"run_id": "a1"}


def test_report_order_routes_come_from_its_router_in_their_old_slot(api):
    routes = api.app.routes
    ours = [(i, r) for i, r in enumerate(routes) if isinstance(r, APIRoute) and r.path == ORDER]
    # The module's own handlers, once each, through its router: no `install(app, ...)` closure is left.
    assert [(sorted(r.methods), r.endpoint) for _, r in ours] == [
        (["GET"], report_order.report_order),
        (["PUT"], report_order.report_order_set),
    ]
    # Where install_report_order put them: after the groups' routes, before the settings catalog's, and so before the
    # web app's catch-all page and the org rule seal that come after every API route.
    first, last = ours[0][0], ours[-1][0]
    assert routes[first - 1].path == "/api/v2/groups/{gid}"
    assert routes[last + 1].path == "/api/v2/settings/catalog"
    page = next(i for i, r in enumerate(routes) if getattr(r, "path", "") == "/{rest:path}")
    assert last < page


def test_the_report_order_contract_is_unchanged(api):
    """Both OpenAPI documents, byte for byte as main served them before the move (taken at 0902b090cd): the deps
    dependency reads the request and adds no parameter, and the operation ids, summaries and schemas stay put."""
    pinned = json.loads((Path(__file__).parent / "fixtures" / "report_order_contract.json").read_text())
    v2 = openapi_v2.spec(api.app)
    assert v2["paths"][ORDER] == pinned["v2"]
    assert {name: v2["components"]["schemas"][name] for name in pinned["schemas"]} == pinned["schemas"]
    assert api.app.openapi()["paths"][ORDER] == pinned["full"]


def test_who_may_order_is_unchanged_through_the_router(api):
    roster(
        api,
        [
            {"id": "ana", "email": "ana@acme.example", "name": "Ana", "primary_for": ["*"]},
            {"id": "ben", "email": "ben@acme.example", "name": "Ben", "reports_to": "ana"},
            {"id": "cara", "email": "cara@acme.example", "name": "Cara", "reports_to": "ana"},
        ],
    )
    for bot in ("ops", "finance"):
        post(api, f"bots/{bot}/definition", {"reports_to": "assistant", "expected_revision": revision(api, bot)})
    denied = put(api, "org/order/assistant", {"reports": ["ops", "finance"]}, token="cara-test", expected=403)
    assert denied["error"]["code"] == "forbidden"
    _, _, ops = setup_attempt(api, "ops")
    put(api, "org/order/assistant", {"reports": ["ops"]}, token=ops["token"], expected=403)
    get(api, "org/order/nobody", expected=404)
    assert [r["id"] for r in put(api, "org/order/assistant", {"reports": ["ops", "finance"]})["reports"]] == [
        "ops",
        "finance",
    ]
    # The write went through the app's own mutation: a retry with the same key answers the same, once.
    key = headers()["Idempotency-Key"]
    body = {"reports": ["finance", "ops"]}
    with api.app.state.store.read() as c:
        before = c.execute("SELECT COUNT(*) FROM events WHERE action='org.order_set'").fetchone()[0]
    first = api.put("/api/v2/org/order/assistant", json=body, headers=headers(key=key))
    again = api.put("/api/v2/org/order/assistant", json=body, headers=headers(key=key))
    assert first.status_code == again.status_code == 200 and first.json() == again.json()
    with api.app.state.store.read() as c:
        after = c.execute("SELECT COUNT(*) FROM events WHERE action='org.order_set'").fetchone()[0]
    assert after - before == 1, "the keyed retry replayed the answer; the write ran once"


def test_two_apps_each_answer_from_their_own_store(tmp_path, api_database, monkeypatch):
    from backend.tests.helpers.api_app import api_client

    monkeypatch.setenv("TICO_READ_RATE_SECONDS", "1")  # shared reads on, as in production (conftest turns them off)
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    built = [api_client(tmp_path / name, api_database) for name in ("one", "two")]
    one, two = (next(b) for b in built)
    try:
        assert one.app.state.store is not two.app.state.store
        for client, name in ((one, "Ops One"), (two, "Ops Two")):
            with client.app.state.store.transaction() as c:
                c.execute("UPDATE bots SET display_name=? WHERE slug='ops'", (name,))
        post(one, "bots/ops/definition", {"reports_to": "assistant", "expected_revision": revision(one, "ops")})
        assert one.app.state.deps.store is one.app.state.store and two.app.state.deps.store is two.app.state.store

        # report_order reads the store of the app it was asked through.
        assert [r["name"] for r in get(one, "org/order/assistant")["reports"]] == ["Ops One"]
        assert get(two, "org/order/assistant")["reports"] == []
        put(one, "org/order/assistant", {"reports": ["ops"]})
        with two.app.state.store.read() as c:
            assert c.execute("SELECT 1 FROM registry_metadata WHERE key='report_order'").fetchone() is None

        # Display names come from each app's own store, and each store counts its own shared reads.
        before = [shared_reads.of(client.app.state.store).computed for client in (one, two)]
        for client, name in ((one, "Ops One"), (two, "Ops Two")):
            task = post(client, "tasks", {"owner": "ops", "title": "Plan"})
            answer = get(client, "tasks/" + task["id"])
            assert answer["task"]["owner_name"] == name and answer["actors"]["bot:ops"] == name
        after = [shared_reads.of(client.app.state.store).computed for client in (one, two)]
        assert [a - b for a, b in zip(after, before)] == [1, 1]

    finally:
        for b in built:
            b.close()


def test_report_order_writes_are_registered_before_the_org_rule_seal(tmp_path, api_database, monkeypatch):
    """org_rule_check.seal gives the built app every write registered while it was built; a route added after it
    could not be sent from a hold. Both report order routes are on the app when the seal runs, and the sealed tables
    are the whole of what the modules registered. Report order registers no replay of its own, so a held order is
    refused "can't be sent from here", as on main."""
    from backend import org_rule_check
    from backend.tests.helpers.api_app import api_client

    at_seal = []
    sealed = org_rule_check.seal

    def spy(app):
        at_seal.extend((r.path, m) for r in app.routes if isinstance(r, APIRoute) for m in r.methods)
        sealed(app)

    monkeypatch.setattr(org_rule_check, "seal", spy)
    (tmp_path / "app").mkdir()
    built = api_client(tmp_path / "app", api_database)
    client = next(built)
    try:
        assert (ORDER, "GET") in at_seal and (ORDER, "PUT") in at_seal
        table, prepare, audience = client.app.state.rule_tables
        assert set(table) == set(org_rule_check.REPLAY) and set(prepare) == set(org_rule_check.PREPARE)
        assert set(audience) == set(org_rule_check.AUDIENCE)
        assert not any("org/order" in str(op) or "order_set" in str(op) for op in table)
    finally:
        built.close()


# Route modules whose install closures became module routers (no-install-closure, wave 1).
MOVED = (
    "app_view",
    "audit_log",
    "brand_icons",
    "documents",
    "fleet_runner_routes",
    "flight",
    "flow_ping",
    "outcome_stats",
    "page_history",
    "people_routes",
    "pipeline_notes_api",
    "preferences_routes",
    "presence",
    "setup_gaps",
    "setup_handoff",
    "task_actions_routes",
    "task_context",
    "task_pipelines_routes",
    "team_icon",
    "template_refresh",
    "thread_api",
    "web_routes",
)
# backend/modules/ route modules whose install closures became module routers (no-install-closure, wave 2).
MOVED += (
    "modules.channels.calendar.calendar_api",
    "modules.channels.calls.call_follow_ups",
    "modules.channels.calls.call_notes",
    "modules.channels.calls.calls",
    "modules.channels.calls.granola_mcp",
    "modules.channels.calls.live_meetings",
    "modules.channels.calls.meeting_importers",
    "modules.channels.calls.meeting_items",
    "modules.channels.calls.meeting_review",
    "modules.channels.calls.meeting_task_links",
    "modules.channels.mail.email_sending",
    "modules.channels.mail.letters",
    "modules.channels.mail.mailboxes",
    "modules.channels.mail.mail",
    "modules.channels.mail.mail_settings",
    "modules.channels.mail.postal_mail",
    "modules.channels.slack.slack_app",
    "modules.channels.slack.slack_bots",
    "modules.channels.slack.slack_channels",
    "modules.channels.slack.slack_threads",
    "modules.feedback.feedback",
    "modules.growth.growth_computed",
    "modules.growth.growth_core",
    "modules.growth.growth_customers",
    "modules.growth.growth_finance",
    "modules.growth.growth_numbers",
    "modules.growth.growth",
    "modules.growth.growth_segments",
    "modules.market.market",
    "modules.market.market_briefing",
    "modules.market.market_spend",
    "modules.market.market_strategy",
    "modules.market.market_watch",
    "modules.support.support_access",
    "modules.support.support",
)
# Core route modules A to F whose install closures became module routers (no-install-closure, wave 3).
MOVED += (
    "access_requests",
    "access_routes",
    "account_routes",
    "api_tools",
    "archive",
    "automation_overview",
    "batch_routes",
    "billing_routes",
    "bot_copy",
    "bot_seats_routes",
    "bot_status_routes",
    "bot_task_tabs",
    "bot_tools",
    "brand",
    "cards",
    "chat_goals",
    "ci_runs",
    "cloud_agents",
    "company_server",
    "company_storage",
    "compute_pool",
    "computers_routes",
    "connectors",
    "context_search",
    "counsel",
    "directory",
    "doc_sources",
    "downloads",
    "dream",
    "file_details",
)
# Core route modules G-M whose install closures became module routers (no-install-closure, wave 4).
MOVED += (
    "general_manager",
    "getting_started",
    "github",
    "github_app",
    "github_reviews",
    "go_live_routes",
    "goal_routes",
    "google_connect",
    "google_workspace",
    "groups",
    "health",
    "heartbeat",
    "history_log",
    "hook_relay",
    "imports",
    "inbound",
    "judge",
    "learned",
    "librarian",
    "librarian_setup",
    "listening",
    "maintenance",
    "maintenance_health",
    "mcp",
    "mcp_connect",
    "mcp_oauth",
    "memory_report",
    "messaging",
    "model_subscriptions",
)

# Core route modules T to Z whose install closures became module routers (no-install-closure, wave 6).
MOVED += (
    "tags",
    "task_bulk_routes",
    "task_caps",
    "task_comments_routes",
    "task_floor_routes",
    "task_followers_routes",
    "task_links_routes",
    "task_list_routes",
    "task_moves_routes",
    "thread_tasks",
    "tico_notices",
    "tico_storage",
    "tool_guides",
    "tool_proxy",
    "tool_settings",
    "tool_templates",
    "triggers",
    "turn_budgets",
    "turns",
    "updates_routes",
    "usage",
    "views",
    "visuals",
    "watchers",
    "web_push",
    "webhooks",
    "website_tools",
    "why_here",
    "worktrees",
)

# Core route modules N-S whose install closures became module routers (no-install-closure, wave 5).
MOVED += (
    "oidc",
    "org_routes",
    "org_rule_check",
    "org_rules",
    "outbound_actions",
    "owner_link",
    "page_apps",
    "pages",
    "performance",
    "personal_alerts",
    "plan_exits",
    "products",
    "profiles",
    "providers_routes",
    "reach",
    "release_schedule_routes",
    "repositories",
    "risk",
    "roadmaps",
    "rule_links",
    "rules",
    "run_view",
    "scim",
    "screen",
    "screen_actions",
    "screen_relay",
    "screening",
    "service_keys",
    "settings_catalog",
    "shared_bots",
    "skill_devices",
    "skill_marketplace",
    "skill_runtime",
    "skill_usage",
    "skills",
    "sleep_idle",
    "sql",
    "stage_order",
    "stage_rules_api",
    "strategy",
    "strategy_setup",
    "subscription_identity",
    "subscription_refresh",
    "subscriptions",
    "system_routines",
)


# The last non-Finance Core route modules whose install closures became module routers (no-install-closure, wave 7).
MOVED += (
    "assistant",
    "automations",
    "bot_settings_routes",
    "browser_commands",
    "browser_exit",
    "claude_login",
    "cloud_machines",
    "credential_cards",
    "credentials",
    "docs",
    "entities.routes",
    "events",
    "file_library",
    "file_signings",
    "files",
    "flow_opinions",
    "integrations",
    "media",
)


# Finance's three route modules, moved into backend/modules/finance/ (A-4): the bills address was already a router, and
# finance_routes and finance_ads_routes left their install closures. backend/modules/finance/registration.py mounts them.
FINANCE = (
    "modules.finance.finance_routes",
    "modules.finance.finance_ads_routes",
    "modules.finance.bills_address",
    "modules.finance.turn_off_routes",  # A-6: the turn-off sheet's resolve actions
)
MOVED += FINANCE


def test_moved_route_modules_answer_from_module_handlers(api):
    """Every route a moved module serves is one of its module-level handlers, added from its router: none is a
    function built inside an install closure (its qualified name would read `install.<locals>.handler`)."""
    served = {name: [] for name in MOVED}
    for route in api.app.routes:
        endpoint = getattr(route, "endpoint", None)
        module = getattr(endpoint, "__module__", "").removeprefix("backend.")
        if module in served:
            served[module].append(endpoint.__qualname__)
    assert {name: found for name, found in served.items() if not found} == {}
    assert {name: [q for q in found if "<locals>" in q] for name, found in served.items()} == {n: [] for n in MOVED}


# Every route Finance serves, in the order create_app added them on main before A-4 (finance_routes.install, then
# finance_ads_routes.install, then the bills address's router). Literal on purpose: a reorder inside a router, which
# can change which handler answers a request, has to change this list too.
FINANCE_ROUTES = (
    ("/api/v2/finance/budgets", "GET", "finance_routes.finance_budgets"),
    ("/api/v2/finance/subscriptions", "GET", "finance_routes.finance_subscriptions_list"),
    ("/api/v2/finance/brief", "GET", "finance_routes.finance_brief"),
    ("/api/v2/finance/pnl", "GET", "finance_routes.finance_pnl"),
    ("/api/v2/finance/balance-sheet", "GET", "finance_routes.finance_balance_sheet"),
    ("/api/v2/finance/transactions", "GET", "finance_routes.finance_transactions"),
    ("/api/v2/finance/cards", "GET", "finance_routes.finance_cards"),
    ("/api/v2/finance/sources", "GET", "finance_routes.finance_sources"),
    ("/api/v2/finance/access", "GET", "finance_routes.finance_access"),
    ("/api/v2/finance/transfers", "GET", "finance_routes.finance_transfers"),
    ("/api/v2/finance/mercury-users", "GET", "finance_routes.finance_mercury_users"),
    ("/api/v2/finance/statements/preview", "POST", "finance_routes.finance_statement_preview"),
    ("/api/v2/finance/attribution-rules", "GET", "finance_routes.finance_attribution_rules"),
    ("/api/v2/finance/attribution/dimensions", "GET", "finance_routes.finance_attribution_dimensions"),
    ("/api/v2/finance/lines/{line_id}/attribution", "GET", "finance_routes.finance_line_attribution"),
    ("/api/v2/finance/bills", "GET", "finance_routes.finance_bills"),
    ("/api/v2/finance/bills/{bill_id}", "GET", "finance_routes.finance_bill"),
    ("/api/v2/estimates", "GET", "finance_routes.finance_estimates"),
    ("/api/v2/locations", "GET", "finance_routes.finance_locations"),
    ("/api/v2/items", "GET", "finance_routes.finance_items"),
    ("/api/v2/items/{item_id}", "GET", "finance_routes.finance_item"),
    ("/api/v2/projects", "GET", "finance_routes.finance_projects"),
    ("/api/v2/projects/{project_id}", "GET", "finance_routes.finance_project"),
    ("/api/v2/finance/invoices", "GET", "finance_routes.finance_invoices"),
    ("/api/v2/finance/invoices/{invoice_id}", "GET", "finance_routes.finance_invoice"),
    ("/api/v2/finance/contacts", "GET", "finance_routes.finance_contacts"),
    ("/api/v2/finance/chart", "GET", "finance_routes.finance_chart"),
    ("/api/v2/finance/pay-from", "GET", "finance_routes.finance_pay_from"),
    ("/api/v2/finance/feed/{feed_id}/expected", "GET", "finance_routes.finance_feed_expected"),
    ("/api/v2/finance/inbox", "GET", "finance_routes.finance_inbox"),
    ("/api/v2/finance/reports/{kind}", "GET", "finance_routes.finance_report"),
    ("/api/v2/finance/tax/sales-tax", "GET", "finance_routes.finance_sales_tax"),
    ("/api/v2/finance/tax/sales-tax.csv", "GET", "finance_routes.finance_sales_tax_csv"),
    ("/api/v2/finance/tax/1099", "GET", "finance_routes.finance_form_1099"),
    ("/api/v2/finance/tax/1099.csv", "GET", "finance_routes.finance_form_1099_csv"),
    ("/api/v2/finance/search", "GET", "finance_routes.finance_search"),
    ("/api/v2/finance/metrics/{name}", "GET", "finance_routes.finance_metric"),
    ("/api/v2/finance/unattributed", "GET", "finance_routes.finance_unattributed"),
    ("/api/v2/finance/close/{month}", "GET", "finance_routes.finance_close"),
    ("/api/v2/finance/action-kinds", "GET", "finance_routes.finance_action_kinds"),
    ("/api/v2/finance/connections", "POST", "finance_routes.finance_connect"),
    ("/api/v2/finance/books/connect", "POST", "finance_routes.finance_books_connect"),
    ("/api/v2/finance/books/return/{flow}", "GET", "finance_routes.finance_books_return"),
    ("/api/v2/finance/books/{connection_id}/disconnect", "POST", "finance_routes.finance_books_disconnect"),
    ("/api/v2/finance/lines/{account_id}", "GET", "finance_routes.finance_line"),
    ("/api/v2/finance/receipts", "GET", "finance_routes.finance_receipts"),
    ("/api/v2/finance/actions", "POST", "finance_routes.finance_act"),
    ("/api/v2/finance/actions/{action_id}", "GET", "finance_routes.finance_action"),
    ("/api/v2/finance/ad-accounts", "GET", "finance_ads_routes.finance_ad_accounts"),
    ("/api/v2/finance/campaigns", "GET", "finance_ads_routes.finance_campaigns_month"),
    ("/api/v2/finance/ad-imports", "POST", "finance_ads_routes.finance_ad_import_save"),
    ("/api/v2/finance/ad-imports/run", "POST", "finance_ads_routes.finance_ad_import_run"),
    ("/api/v2/finance/ad-accounts/{ad_account_id}", "PATCH", "finance_ads_routes.finance_ad_account_patch"),
    ("/api/v2/finance/bills-address", "PUT", "bills_address.bills_address_set"),
    # A-6, after the bills address: the turn-off sheet's resolve actions
    ("/api/v2/finance/turn-off/freeze-cards", "POST", "turn_off_routes.freeze_cards"),
    ("/api/v2/finance/turn-off/acknowledge", "POST", "turn_off_routes.acknowledge"),
)


def test_finance_mounts_its_three_routers_in_their_old_order_and_serves_nothing_else(api):
    """create_app adds Finance's routes through its registration's `mount` (A-4): each route at a Finance path and
    method is served once, by its Finance handler, in the order before the move, whichever module adds it."""
    from backend.modules.finance import finance_ads_routes, finance_routes

    wanted = {(path, methods) for path, methods, _ in FINANCE_ROUTES}
    served = []
    for route in api.app.routes:
        methods = ",".join(sorted(getattr(route, "methods", None) or ()))
        if (getattr(route, "path", ""), methods) in wanted:
            endpoint = route.endpoint
            where = endpoint.__module__.removeprefix("backend.modules.finance.")
            served.append((route.path, methods, f"{where}.{endpoint.__name__}"))
    assert len(FINANCE_ROUTES) == 56 and served == list(FINANCE_ROUTES)
    assert not hasattr(finance_routes, "install") and not hasattr(finance_ads_routes, "install")


def test_injected_deps_resolve_without_a_worker_thread(monkeypatch):
    """`deps: Injected` is read on the event loop: a sync dependency would take a worker-pool thread on every request
    before the handler runs (an async runner renewal would wait for a free worker before it records its arrival)."""
    from fastapi.dependencies import utils as dependency_utils
    from fastapi.testclient import TestClient

    from backend import deps

    dispatched = []
    pooled = dependency_utils.run_in_threadpool

    async def counting(call, *args, **kwargs):
        dispatched.append(getattr(call, "__name__", repr(call)))
        return await pooled(call, *args, **kwargs)

    monkeypatch.setattr(dependency_utils, "run_in_threadpool", counting)
    made = api_routing.router()

    @made.get("/api/v2/probe")
    async def probe(request: deps.Request, services: deps.Injected):
        return {"same": services is request.app.state.deps}

    app = FastAPI()
    app.state.deps = deps.Deps(store=None, auth=None, mutate=lambda *a: None, settings=None)
    api_routing.include(app, made)
    with TestClient(app) as client:
        assert client.get("/api/v2/probe").json() == {"same": True}
    assert dispatched == []


def _things(declare):
    """An app with two stable routes, their handlers declaring for the request guard only when `declare`."""
    made = api_routing.router()
    limit = api_routing.guarded(body_limit=api_routing.BodyLimit(5_000_000, roles=("bot",)))
    door = api_routing.guarded(public_auth="sign_in")

    def same(handler):
        return handler  # the undeclared twin of each decorator

    @made.post("/api/v2/things", **api_v2("Health", "makeThing", "Make a thing"))
    @(limit if declare else same)
    def make():
        return {}

    @made.get("/api/v2/things/open", **api_v2("Health", "openThing", "An open thing", security=[]))
    @(door if declare else same)
    def opened():
        return {}

    @made.get("/api/v2/things/plain")
    def plain():
        return {}

    app = FastAPI()
    api_routing.include(app, made)
    return app


def test_what_a_handler_declares_for_the_guard_rides_include_and_stays_out_of_the_document():
    app = _things(declare=True)
    routes = {route.path: route for route in app.routes if isinstance(route, api_routing.TicoRoute)}
    assert routes["/api/v2/things"].guard == api_routing.Guard(
        body_limit=api_routing.BodyLimit(5_000_000, roles=("bot",))
    )
    assert routes["/api/v2/things/open"].guard == api_routing.Guard(public_auth="sign_in")
    assert routes["/api/v2/things/plain"].guard is None
    assert openapi_v2.spec(app) == openapi_v2.spec(_things(declare=False))
    with pytest.raises(ValueError):
        api_routing.guarded(public_auth="everyone")  # type: ignore[arg-type]  # a value the type refuses, at run time too
    with pytest.raises(ValueError):
        api_routing.guarded()
    limit = api_routing.BodyLimit(1024)
    with pytest.raises(ValueError):
        api_routing.guarded(public_auth="all", body_limit=limit)  # answered before the limit is read
    made = api_routing.router()

    @made.post("/api/v2/doors")
    @api_routing.guarded(public_auth="sign_in", body_limit=limit)  # no sign-in, the write checks still read
    def door():
        return {}

    app = FastAPI()
    api_routing.include(app, made)
    (route,) = [r for r in app.routes if isinstance(r, api_routing.TicoRoute)]
    assert route.guard == api_routing.Guard(public_auth="sign_in", body_limit=limit)
