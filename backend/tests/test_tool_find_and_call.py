"""`tico_find` and `tico_call`: discovery over callable tools and tool-less v2 routes, with full gate parity."""

import io
import json

import pytest

from backend.tests.helpers.agents import credential, hermes_bot
from backend.tests.helpers.api import post, setup_attempt
from backend.tests.helpers.assistant import assistant_turn
from backend.tests.helpers.counsel import counsel_on, counsel_run
from backend.tests.helpers.mcp import call, rpc
from backend.tests.helpers.member_bots import agent_ops, turn  # noqa: F401
from clients import cli_spec, hubcli, hubtools
from clients.commands._find import find_operations, forget_openapi_cache
from clients.tico import APIError, Client


class FakeApi:
    """In-memory stub for unit tests of Protocol, `tico_find`, and `tico_call`."""

    def __init__(self, me=None, features=None, openapi=None, fail_openapi=False):
        self.me = me or {}
        self.features = features or {}
        self.openapi = openapi
        self.fail_openapi = fail_openapi
        self.calls = []
        self.openapi_reads = 0

    def get(self, path, /, **query):
        self.calls.append(("GET", path, query))
        if path == "me":
            return self.me
        if path == "config":
            return {"features": self.features}
        if path == "openapi.json":
            self.openapi_reads += 1
            if self.fail_openapi:
                raise APIError("unavailable", "offline", status=503)
            return self.openapi or {"paths": {}}
        return {"ok": True, "path": path, "query": query}

    def post(self, path, body=None, key=None):
        self.calls.append(("POST", path, body, key))
        return {"ok": True, "path": path, "body": body}

    def call(self, method, path, body=None, key=None, query=None, delegate=False):
        self.calls.append((method, path, body, key, query, delegate))
        return {"ok": True, "method": method, "path": path, "body": body, "query": query, "delegate": delegate}


def _rpc_call(protocol, name, arguments=None):
    return protocol.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}
    )


def _sample_openapi():
    return {
        "paths": {
            "/api/v2/answers/{answer_id}/undo": {
                "post": {
                    "operationId": "undoAnswer",
                    "summary": "Take a task answer back",
                    "tags": ["Tasks"],
                    "parameters": [
                        {"name": "answer_id", "in": "path", "required": True, "description": "The answer id"},
                        {"name": "Idempotency-Key", "in": "header", "required": True},
                    ],
                }
            },
            # Finance route with no tool: must be hidden when finance module is off.
            "/api/v2/finance/reconcile-drafts": {
                "post": {
                    "operationId": "reconcileFinanceDrafts",
                    "summary": "Reconcile finance ledger drafts",
                    "tags": ["Finance"],
                    "parameters": [{"name": "month", "in": "query", "required": False}],
                }
            },
        }
    }


def test_tico_call_tool_form_matches_direct_gate_refusals():
    """`tico_call(tool=...)` returns the exact same refusal as a direct `tools/call` across every gate check."""
    cases = [
        # (kind, local, off, tool_name, arguments)
        ("bot", False, frozenset(), "tico_no_such_tool_ever", {}),
        ("bot", False, frozenset(), "tico_inbox_show", {}),
        ("bot", False, frozenset(), "tico_bot_archive", {"bot": "ops"}),
        ("bot", False, frozenset(), "tico_bot_create", {"slug": "x", "name": "X"}),
        ("owner", False, frozenset(), "tico_update_create", {"body": "hi"}),
        ("owner", False, frozenset({"finance"}), "tico_finance_report", {}),
        ("bot", False, frozenset(), "tico_doc_fetch", {"url": "https://acme.example"}),
        ("bot", True, frozenset(), "tico_task_show", {}),
        ("bot", True, frozenset(), "tico_task_list", {"limit": "not-an-int"}),
        ("bot", True, frozenset(), "tico_whoami", {"unexpected": True}),
    ]
    for kind, local, off, target, target_args in cases:
        api = FakeApi(me={"kind": kind})
        protocol = hubtools.Protocol(api, api_error=APIError, local=local, kind=kind, off=off)
        direct = _rpc_call(protocol, target, target_args)
        bridged = _rpc_call(protocol, "tico_call", {"tool": target, "arguments": target_args})
        assert bridged == direct, f"gate mismatch for ({kind}, local={local}, off={off}, {target})"


def test_tico_call_rejects_bad_forms_and_recursion():
    api = FakeApi(me={"kind": "owner"})
    protocol = hubtools.Protocol(api, api_error=APIError, local=True, kind="owner", off=frozenset())

    for bad_args, snippet in (
        ({}, "either tool"),
        ({"tool": "tico_whoami", "method": "GET", "path": "me"}, "not both"),
        ({"arguments": {}, "path": "me"}, "not both"),
        ({"tool": "   "}, "needs tool"),
        ({"tool": "tico_call", "arguments": {"tool": "tico_whoami"}}, "cannot call tico_call"),
        ({"tool": "tico_find", "arguments": {"query": "snooze"}}, "cannot call tico_find"),
        ({"method": "GET"}, "route form needs"),
        ({"path": "me"}, "route form needs"),
    ):
        reply = _rpc_call(protocol, "tico_call", bad_args)
        assert reply["result"]["isError"] is True, bad_args
        assert reply["result"]["structuredContent"]["error"] == "usage", bad_args
        assert snippet in reply["result"]["structuredContent"]["detail"], bad_args


def test_tico_call_runs_unlisted_tool_and_forwards_operation_id():
    api = FakeApi(me={"kind": "bot", "tool_profile": "developer"})
    protocol = hubtools.Protocol(api, api_error=APIError, local=True, kind="bot", profile="developer", off=frozenset())

    listed = {
        t["name"]
        for t in protocol.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"]
    }
    assert {"tico_find", "tico_call"} <= listed
    assert "tico_whoami" not in listed

    reply = _rpc_call(protocol, "tico_call", {"tool": "tico_whoami"})
    assert reply["result"]["isError"] is False
    assert reply["result"]["structuredContent"]["kind"] == "bot"

    # Top-level operation_id forwards to a writing target tool when not set in arguments.
    write_reply = _rpc_call(
        protocol,
        "tico_call",
        {"tool": "tico_update_create", "arguments": {"body": "- Shipped it"}, "operation_id": "op-42"},
    )
    assert write_reply["result"]["isError"] is False
    assert any(c[0] == "POST" and c[3] == "op-42" for c in api.calls)


def test_tico_call_route_form_allows_people_and_agents():
    # Everyone offered tico_call (people, Agent Ops, regular agents, external agents) can use the route form.
    for kind in ("owner", "admin", "member", "botops", "bot", "agent"):
        api = FakeApi(me={"kind": kind})
        protocol = hubtools.Protocol(api, api_error=APIError, local=False, kind=kind, off=frozenset())
        args = {"method": "GET", "path": "/api/v2/tasks", "query": {"limit": 5}}
        if kind == "botops":
            args["on_behalf_of"] = "t1"
        reply = _rpc_call(protocol, "tico_call", args)
        assert reply["result"]["isError"] is False, (kind, reply)
        out = reply["result"]["structuredContent"]
        assert out["method"] == "GET" and out["path"] == "tasks" and out["query"] == {"limit": 5}
        assert out["delegate"] == ("t1" if kind == "botops" else False)


def test_agent_allowed_server_routes_are_offered_to_agents():
    for name in (
        "tico_task_unsnooze",
        "tico_doc_archive",
        "tico_file_archive",
        "tico_tool_add",
        "tico_tool_update",
        "tico_tool_remove",
    ):
        offered = set(hubtools.offered_to(hubtools.BY_NAME[name]))
        assert {"bot", "agent"} <= offered, name


def test_route_form_and_tico_api_refuse_mcp_reentry_and_path_traversal():
    api = FakeApi(me={"kind": "owner"})
    protocol = hubtools.Protocol(api, api_error=APIError, local=False, kind="owner", off=frozenset())

    for tool_name in ("tico_call", "tico_api"):
        for bad_path in ("mcp", "/api/v2/mcp", "mcp/sub", "/api/v2/%6dcp", "MCP?x=1"):
            reply = _rpc_call(protocol, tool_name, {"method": "POST", "path": bad_path, "body": {}})
            assert reply["result"]["isError"] is True, (tool_name, bad_path)
            assert reply["result"]["structuredContent"]["error"] == "usage"
            assert "mcp" in reply["result"]["structuredContent"]["detail"].lower()

        for bad_path in (
            "../healthz",
            "tasks/../../healthz",
            "%2e%2e/healthz",
            "%2E%2e%2fhealthz",
            "./tasks",
            "%2e/tasks",
            "#/../mcp",
            "#/../../../healthz",
        ):
            reply = _rpc_call(protocol, tool_name, {"method": "GET", "path": bad_path})
            assert reply["result"]["isError"] is True, (tool_name, bad_path)
            assert reply["result"]["structuredContent"]["error"] == "usage"
            assert "/api/v2/" in reply["result"]["structuredContent"]["detail"]
    assert api.calls == []

    # Task number paths containing `#` (e.g. `tasks/#18945`) stay allowed.
    task_num = _rpc_call(protocol, "tico_call", {"method": "GET", "path": "tasks/#18945"})
    assert task_num["result"]["isError"] is False
    assert task_num["result"]["structuredContent"]["path"] == "tasks/#18945"

    # InProcessApi._send enforces the same normalized-path boundary independently of _api_path.
    from backend.mcp import InProcessApi

    in_process = InProcessApi(None, None, "Bearer tok", "http://127.0.0.1")
    for escaped in ("#/../mcp", "#/../../../healthz", "../healthz", "mcp", "%6dcp"):
        with pytest.raises(ValueError, match="/api/v2/"):
            in_process._send("GET", escaped)

    # Empty body defaults to {} on POST/PUT/PATCH and stays None on DELETE/GET.
    for method, expected_body in (("POST", {}), ("PUT", {}), ("PATCH", {}), ("DELETE", None), ("GET", None)):
        reply = _rpc_call(protocol, "tico_call", {"method": method, "path": "tasks/t1"})
        assert reply["result"]["isError"] is False
        assert reply["result"]["structuredContent"]["body"] == expected_body


def test_unknown_kind_refuses_find_and_call_retryably_and_recovers_after_transient_me_503():
    class FlakyMeApi(FakeApi):
        def __init__(self):
            super().__init__(me={"kind": "bot"})
            self.fail_me = True

        def get(self, path, /, **query):
            if path == "me" and self.fail_me:
                self.calls.append(("GET", "me", query))
                raise APIError("unavailable", "Service Unavailable", status=503, retryable=True)
            return super().get(path, **query)

    api = FlakyMeApi()
    protocol = hubtools.Protocol(api, api_error=APIError, local=True)

    # While /me fails, tico_find and tico_call refuse with a retryable error; other tools keep existing pass-through.
    for name, args in (("tico_find", {"query": "snooze"}), ("tico_call", {"tool": "tico_whoami"})):
        reply = _rpc_call(protocol, name, args)
        assert reply["result"]["isError"] is True, name
        err = reply["result"]["structuredContent"]
        assert err["error"] == "unavailable" and err["retryable"] is True

    other = _rpc_call(protocol, "tico_goal_list", {})
    assert other["result"]["isError"] is False

    # Once /me recovers, the failed lookup was not cached and both tools succeed.
    api.fail_me = False
    r_find = _rpc_call(protocol, "tico_find", {"query": "snooze a task"})
    assert r_find["result"]["isError"] is False
    assert r_find["result"]["structuredContent"]["tools"][0]["name"] == "tico_task_snooze"
    r_call = _rpc_call(protocol, "tico_call", {"tool": "tico_whoami"})
    assert r_call["result"]["isError"] is False
    assert r_call["result"]["structuredContent"]["kind"] == "bot"


def test_profile_is_not_cached_while_me_is_failing():
    """A transient /me 503 must not permanently cache an empty profile for a developer code agent."""

    class FlakyDevApi(FakeApi):
        def __init__(self):
            super().__init__(me={"kind": "bot", "tool_profile": "developer"})
            self.fail_me = True

        def get(self, path, /, **query):
            if path == "me" and self.fail_me:
                raise APIError("unavailable", "Service Unavailable", status=503, retryable=True)
            return super().get(path, **query)

    api = FlakyDevApi()
    protocol = hubtools.Protocol(api, api_error=APIError, local=True)
    before = protocol.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"]
    assert len(before) > len(hubtools.DEVELOPER_TOOLS)
    assert protocol.profile() is None

    api.fail_me = False
    after = {
        t["name"]
        for t in protocol.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})["result"]["tools"]
    }
    assert after == hubtools.DEVELOPER_TOOLS - {"tico_bot_app_view"}


def test_counsel_is_refused_both_tools():
    api = FakeApi(me={"kind": "counsel"})
    protocol = hubtools.Protocol(api, api_error=APIError, local=False, kind="counsel", off=frozenset())
    listed = {
        t["name"]
        for t in protocol.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"]
    }
    assert "tico_find" not in listed and "tico_call" not in listed
    for name, args in (("tico_find", {"query": "task"}), ("tico_call", {"tool": "tico_whoami"})):
        reply = _rpc_call(protocol, name, args)
        assert reply["result"]["isError"] is True
        assert reply["result"]["structuredContent"]["error"] == "forbidden"


def test_assistant_can_find_and_call_within_assistant_gates():
    api = FakeApi(me={"kind": "assistant"}, openapi=_sample_openapi())
    protocol = hubtools.Protocol(api, api_error=APIError, local=False, kind="assistant", off=frozenset())
    listed = {
        t["name"]
        for t in protocol.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"]
    }
    assert {"tico_find", "tico_call"} <= listed
    # Assistant can discover routes and person tools, never agents-only tools like tico_update_create.
    found = _rpc_call(protocol, "tico_find", {"query": "update create", "limit": 20})["result"]["structuredContent"]
    assert all(t["name"] != "tico_update_create" for t in found["tools"])
    found_route = _rpc_call(protocol, "tico_find", {"query": "undo answer", "limit": 5})["result"]["structuredContent"]
    assert any(rt["path"] == "/api/v2/answers/{answer_id}/undo" for rt in found_route["routes"])
    # Calling an agents-only tool through tico_call stays forbidden.
    bot_only = _rpc_call(protocol, "tico_call", {"tool": "tico_update_create", "arguments": {"body": "x"}})
    assert bot_only["result"]["isError"] is True
    assert bot_only["result"]["structuredContent"]["error"] == "forbidden"


def test_tico_find_respects_gate_rules_limit_and_openapi_cache():
    forget_openapi_cache()
    openapi = _sample_openapi()

    # 1. Owner finds snooze tool with schema, plus tool-less OpenAPI routes, cached after one read.
    owner_api = FakeApi(me={"kind": "owner"}, openapi=openapi)
    owner = hubtools.Protocol(owner_api, api_error=APIError, local=False, kind="owner", off=frozenset({"finance"}))
    r1 = _rpc_call(owner, "tico_find", {"query": "snooze a task", "limit": 5})
    assert r1["result"]["isError"] is False
    out1 = r1["result"]["structuredContent"]
    assert len(out1["tools"]) + len(out1["routes"]) <= 5
    assert out1["tools"][0]["name"] == "tico_task_snooze"
    assert "inputSchema" in out1["tools"][0] and "description" in out1["tools"][0]
    assert owner_api.openapi_reads == 1

    # Searching for a tool-less contract route returns it with compact path/query parameters (no Idempotency-Key header).
    r2 = _rpc_call(owner, "tico_find", {"query": "undo answer", "limit": 5})
    out2 = r2["result"]["structuredContent"]
    assert any(rt["path"] == "/api/v2/answers/{answer_id}/undo" and rt["method"] == "POST" for rt in out2["routes"])
    undo_rt = next(rt for rt in out2["routes"] if rt["path"] == "/api/v2/answers/{answer_id}/undo")
    assert undo_rt["parameters"] == [
        {"name": "answer_id", "in": "path", "required": True, "description": "The answer id"}
    ]
    assert owner_api.openapi_reads == 1  # cached for the process

    # Module-off finance route and tools are excluded; tico_find, tico_call, and UNLISTED are excluded.
    r3 = _rpc_call(owner, "tico_find", {"query": "reconcile finance ledger", "limit": 10})
    out3 = r3["result"]["structuredContent"]
    assert all(not t["name"].startswith("tico_finance_") for t in out3["tools"])
    assert all("finance" not in rt["path"] for rt in out3["routes"])
    r4 = _rpc_call(owner, "tico_find", {"query": "whoami identity", "limit": 20})
    out4 = r4["result"]["structuredContent"]
    assert all(t["name"] not in ("tico_find", "tico_call", "tico_finance_card_fill") for t in out4["tools"])
    # Owner is never shown bot-only tools or local-only tools on the server door.
    r5 = _rpc_call(owner, "tico_find", {"query": "fetch web doc", "limit": 20})
    assert all(not hubtools.BY_NAME[t["name"]].get("local") for t in r5["result"]["structuredContent"]["tools"])
    r6 = _rpc_call(owner, "tico_find", {"query": "update create", "limit": 20})
    assert all(
        "owner" in hubtools.offered_to(hubtools.BY_NAME[t["name"]]) for t in r6["result"]["structuredContent"]["tools"]
    )

    # 2. Bot never sees uncallable tools, and sees matching v2 routes.
    bot_api = FakeApi(me={"kind": "bot"}, openapi=openapi)
    bot = hubtools.Protocol(bot_api, api_error=APIError, local=False, kind="bot", off=frozenset())
    rb1 = _rpc_call(bot, "tico_find", {"query": "inbox show archive bot", "limit": 20})
    bot_out = rb1["result"]["structuredContent"]
    assert all("bot" in hubtools.offered_to(hubtools.BY_NAME[t["name"]]) for t in bot_out["tools"])
    assert not {"tico_inbox_show", "tico_bot_archive"} & {t["name"] for t in bot_out["tools"]}
    rb2 = _rpc_call(bot, "tico_find", {"query": "undo answer", "limit": 5})
    assert any(rt["path"] == "/api/v2/answers/{answer_id}/undo" for rt in rb2["result"]["structuredContent"]["routes"])
    assert bot_api.openapi_reads == 1

    # Limit and query length bounds are enforced.
    over = _rpc_call(bot, "tico_find", {"query": "task", "limit": 21})
    assert over["result"]["isError"] is True and over["result"]["structuredContent"]["error"] == "validation"
    too_long = _rpc_call(bot, "tico_find", {"query": "x" * 301})
    assert too_long["result"]["isError"] is True and too_long["result"]["structuredContent"]["error"] == "validation"
    with pytest.raises(ValueError, match="300"):
        find_operations(bot_api, {"query": "x" * 301}, kind="bot")
    exact_two = _rpc_call(bot, "tico_find", {"query": "task", "limit": 2})
    assert len(exact_two["result"]["structuredContent"]["tools"]) == 2

    # Direct find_operations with unknown kind (e.g. CLI when /me fails) returns tools only and never reads openapi.json.
    unknown_api = FakeApi(me={}, openapi=openapi)
    ru = find_operations(unknown_api, {"query": "undo answer", "limit": 5}, kind=None)
    assert ru["routes"] == []
    assert unknown_api.openapi_reads == 0

    # OpenAPI read failure degrades cleanly to tools only without crashing or caching failure.
    offline_api = FakeApi(me={"kind": "owner"}, fail_openapi=True)
    offline = hubtools.Protocol(offline_api, api_error=APIError, local=True, kind="owner", off=frozenset())
    ro = _rpc_call(offline, "tico_find", {"query": "snooze a task", "limit": 3})
    assert ro["result"]["isError"] is False
    assert ro["result"]["structuredContent"]["tools"][0]["name"] == "tico_task_snooze"
    assert ro["result"]["structuredContent"]["routes"] == []


def test_tico_find_default_answer_stays_small():
    """A default-limit search on realistic queries keeps full descriptions intact and stays under 12 KB."""
    api = FakeApi(me={"kind": "bot"})
    protocol = hubtools.Protocol(api, api_error=APIError, local=True, kind="bot", off=frozenset())
    for query in ("snooze a task", "create a task", "publish a page", "send email"):
        reply = _rpc_call(protocol, "tico_find", {"query": query})
        assert reply["result"]["isError"] is False
        out = reply["result"]["structuredContent"]
        assert len(out["tools"]) <= 5
        size = len(json.dumps(out))
        assert size <= 12288, f"{query!r} answer was {size} bytes"
        for item in out["tools"]:
            assert item["description"] == hubtools.BY_NAME[item["name"]]["description"]


def test_local_mcp_marks_tico_call_tool_form_with_target_tool_name():
    """Local MCP marks `tico_call` tool-form calls under the target tool name, route-form under `tico_call`, and `tico_find` under `tico_find`."""
    forget_openapi_cache()

    class _Response(io.BytesIO):
        def __init__(self, payload):
            super().__init__(json.dumps(payload).encode())
            self.headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _Opener:
        def __init__(self, script):
            self.script, self.calls = list(script), []

        def open(self, req, timeout=None):
            self.calls.append(req)
            return _Response(self.script.pop(0))

    client = Client("https://runner.example", "tok", retries=0)
    client.opener = _Opener(
        [
            {"actor": "bot:ops", "kind": "bot"},  # Protocol.kind() lookup before the first call
            {"task": {"id": "T1", "title": "One", "status": "open"}},  # tico_call -> tico_task_show
            {"actor": "bot:ops", "kind": "bot"},  # _as_person() lookup on first route-form call
            {"task": {"id": "T2", "title": "Two", "status": "open"}},  # route-form GET tasks/T2
            {"task": {"id": "T3", "title": "Three", "status": "open"}},  # second route-form GET tasks/T3
            {"features": {}},  # tico_find -> self.off() config read
            _sample_openapi(),  # tico_find -> openapi.json read
        ]
    )
    protocol = hubtools.Protocol(client, api_error=APIError, local=True)

    r_tool = _rpc_call(protocol, "tico_call", {"tool": "tico_task_show", "arguments": {"id": "T1"}})
    assert r_tool["result"]["isError"] is False
    r_route1 = _rpc_call(protocol, "tico_call", {"method": "GET", "path": "tasks/T2"})
    assert r_route1["result"]["isError"] is False
    r_route2 = _rpc_call(protocol, "tico_call", {"method": "GET", "path": "tasks/T3"})
    assert r_route2["result"]["isError"] is False
    r_find = _rpc_call(protocol, "tico_find", {"query": "snooze a task"})
    assert r_find["result"]["isError"] is False

    seen = [
        (req.full_url.removeprefix("https://runner.example"), req.get_header("X-tico-tool"))
        for req in client.opener.calls
    ]
    assert seen == [
        ("/api/v2/me", None),
        ("/api/v2/tasks/T1", "local:tico_task_show"),
        ("/api/v2/me", "local:tico_call"),
        ("/api/v2/tasks/T2", None),
        ("/api/v2/tasks/T3", "local:tico_call"),
        ("/api/v2/config", "local:tico_find"),
        ("/api/v2/openapi.json", None),
    ]


def test_tico_find_cli_command_parses_and_runs():
    parsed = hubcli.parser().parse_args(["find", "snooze", "a", "task", "--limit", "3"])
    spec = cli_spec.of(parsed)
    assert spec is not None and spec.tool == "tico_find"
    api = FakeApi(me={"kind": "bot"})
    out = spec.call(api, parsed)
    assert out["tools"][0]["name"] == "tico_task_snooze"
    assert len(out["tools"]) <= 3
    assert out["routes"] == []


def test_tico_find_and_call_over_http_mcp(api, agent_ops):
    """End-to-end check on `/api/v2/mcp` for owner, bot, external agent, Agent Ops, Assistant, and Rules Owner."""
    forget_openapi_cache()
    hermes_bot(api)
    bot_token = setup_attempt(api, "ops")[2]["token"]
    agent_token = credential(api)["token"]
    botops_token = turn(api, agent_ops, person="ana-test")["token"]

    # Owner: find returns tools + tool-less contract routes; call works in both tool and route forms; tico_api still works.
    err, found = call(api, "tico_find", {"query": "snooze a task", "limit": 5}, token="ana-test")
    assert not err and found["tools"][0]["name"] == "tico_task_snooze"
    err, who = call(api, "tico_call", {"tool": "tico_whoami"}, token="ana-test")
    assert not err and who["actor"] == "human:ana"
    err, route_who = call(api, "tico_call", {"method": "GET", "path": "me"}, token="ana-test")
    assert not err and route_who["actor"] == "human:ana"
    err, legacy_api = call(api, "tico_api", {"method": "GET", "path": "me"}, token="ana-test")
    assert not err and legacy_api["actor"] == "human:ana"
    # Bodyless POST sends {} on the server door (same as stdio), avoiding 422 on empty-model routes.
    err, turned_on = call(api, "tico_call", {"method": "POST", "path": "assistant/turn-on"}, token="ana-test")
    assert not err and isinstance(turned_on, dict), turned_on
    # Task-number paths containing `#` still reach their v2 route through both _api_path and InProcessApi._send.
    made_task = post(api, "tasks", {"owner": "ops", "title": "Hash path", "body": "Check #id."}, token="ana-test")
    number = (made_task.get("task") or made_task)["number"]
    err, hash_shown = call(api, "tico_call", {"method": "GET", "path": f"tasks/#{number}"}, token="ana-test")
    assert not err and hash_shown["task"]["number"] == number, hash_shown

    # Agent Ops: route form delegates to requester (matching tico_api), tool form runs as Agent Ops.
    err, ops_route = call(api, "tico_call", {"method": "GET", "path": "me"}, token=botops_token)
    assert not err and ops_route["actor"] == "human:ana"
    err, ops_tool = call(api, "tico_call", {"tool": "tico_whoami"}, token=botops_token)
    assert not err and ops_tool["actor"] == "bot:botops"

    # Bot and external agent: both tool form and route form work; uncallable tools are still refused.
    for tok, expected_prefix in ((bot_token, "bot:ops"), (agent_token, "bot:")):
        err, bf = call(api, "tico_find", {"query": "undo answer", "limit": 5}, token=tok)
        assert not err and any(rt["path"] == "/api/v2/answers/{answer_id}/undo" for rt in bf["routes"])
        err, bw = call(api, "tico_call", {"tool": "tico_whoami"}, token=tok)
        assert not err and bw["actor"].startswith(expected_prefix)
        err, br = call(api, "tico_call", {"method": "GET", "path": "me"}, token=tok)
        assert not err and br["actor"].startswith(expected_prefix)
        err, bi = call(api, "tico_call", {"tool": "tico_inbox_show"}, token=tok)
        assert err and bi["error"] == "forbidden"

    # Rules Owner (counsel): neither tool is listed, and both are refused.
    counsel_on(api)
    post(api, "tasks", {"owner": "rules-owner", "title": "Check rule", "body": "Review."})
    counsel_tok = counsel_run(api)[1]["token"]
    counsel_listed = {t["name"] for t in rpc(api, "tools/list", token=counsel_tok)["result"]["tools"]}
    assert "tico_find" not in counsel_listed and "tico_call" not in counsel_listed
    err, cf = call(api, "tico_find", {"query": "rules"}, token=counsel_tok)
    assert err and cf["error"] == "forbidden"
    err, cc = call(api, "tico_call", {"tool": "tico_rules_list"}, token=counsel_tok)
    assert err and cc["error"] == "forbidden"

    # Assistant turn: both tools are listed and work inside Assistant's own gates.
    _, asst_attempt = assistant_turn(api, "ben-test", "Check my tasks")
    asst_tok = asst_attempt["token"]
    asst_listed = {t["name"] for t in rpc(api, "tools/list", token=asst_tok)["result"]["tools"]}
    assert {"tico_find", "tico_call"} <= asst_listed
    err, af = call(api, "tico_find", {"query": "phone number", "limit": 10}, token=asst_tok)
    assert not err and any(rt["path"] == "/api/v2/inbound/phone-requests" for rt in af["routes"]), af
    err, ac_read = call(api, "tico_call", {"method": "GET", "path": "me"}, token=asst_tok)
    assert not err and ac_read["actor"] == "human:ben"
    err, ac_person = call(api, "tico_call", {"tool": "tico_sql", "arguments": {"sql": "SELECT 1"}}, token=asst_tok)
    assert err and ac_person["error"] == "person_only"
    err, ac_bot_only = call(
        api, "tico_call", {"tool": "tico_update_create", "arguments": {"body": "x"}}, token=asst_tok
    )
    assert err and ac_bot_only["error"] == "forbidden"
