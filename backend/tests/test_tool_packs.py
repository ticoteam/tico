"""Tool packs and per-company short MCP tool listing (`clients/commands/_registry.py`, `_access.py`, `_mcp.py`, `backend/mcp.py`)."""

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing

import pytest

from backend import bot_settings as BS, mcp as MCP
from backend.tests.helpers.agents import credential, hermes_bot
from backend.tests.helpers.api import claim, get, headers, post, ready
from backend.tests.helpers.assistant import assistant_turn
from backend.tests.helpers.counsel import counsel_on, counsel_run
from backend.tests.helpers.mcp import call, rpc
from backend.tests.helpers.member_bots import agent_ops, turn  # noqa: F401
from clients import hubtools
from clients.commands._registry import INSTRUCTIONS
from clients.tico import APIError


class _LocalBridgeApi:
    """Routes local `Protocol` HTTP reads (`me`, `config`) through the FastAPI `TestClient`."""

    def __init__(self, api, token):
        self.api = api
        self.token = token
        self.me_reads = 0

    def get(self, path, /, **query):
        if path == "me":
            self.me_reads += 1
        r = self.api.get("/api/v2/" + path, params=query or None, headers=headers(self.token))
        if r.status_code >= 400:
            raise APIError("http_error", r.text, status=r.status_code)
        return r.json()

    def post(self, path, body=None, key=None):
        r = self.api.post("/api/v2/" + path, json=body or {}, headers=headers(self.token))
        if r.status_code >= 400:
            raise APIError("http_error", r.text, status=r.status_code)
        return r.json()

    def call(self, method, path, body=None, key=None, query=None, delegate=False):
        r = self.api.request(
            method,
            "/api/v2/" + path.lstrip("/"),
            json=body,
            params=query or None,
            headers=headers(self.token),
        )
        if r.status_code >= 400:
            raise APIError("http_error", r.text, status=r.status_code)
        return r.json()


def _stored_tool_listing(db_path, key=MCP.TOOL_LISTING_KEY):
    with closing(sqlite3.connect(db_path)) as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()
    return None if row is None else row[0]


def _bot_attempt_token(api, runner_info, bot, ready_bots):
    with api.app.state.store.read() as c:
        row = c.execute("SELECT generation FROM assignments WHERE bot=?", (bot,)).fetchone()
        gen = row[0] if row else 0
    if not row:
        post(
            api,
            f"bots/{bot}/assignment",
            {"runner_id": runner_info["runner_id"], "expected_generation": gen},
            token="ana-test",
        )
    ready(api, runner_info, ready_bots)
    post(api, "chat/" + bot, {"text": "Please check status."})
    return claim(api, runner_info, bot)["token"]


def _setup_callers(api, agent_ops_runner):
    """Build tokens for every caller kind: owner, admin, member, plain/code/feature bots, agent, botops, assistant, counsel."""
    plain_bot, code_bot, feature_bot = "ops", "finance", "doc-updater"
    with api.app.state.store.transaction() as c:
        BS.update(c, plain_bot, {"template": "librarian"})
        BS.update(c, code_bot, {"template": "builder"})
        BS.update(c, feature_bot, {"template": "feature-owner"})

    hermes_bot(api)
    ready_bots = ["botops", plain_bot, code_bot, feature_bot]
    plain_tok = _bot_attempt_token(api, agent_ops_runner, plain_bot, ready_bots)
    code_tok = _bot_attempt_token(api, agent_ops_runner, code_bot, ready_bots)
    feature_tok = _bot_attempt_token(api, agent_ops_runner, feature_bot, ready_bots)
    agent_tok = credential(api)["token"]
    botops_tok = turn(api, agent_ops_runner, person="ana-test")["token"]
    _, asst_attempt = assistant_turn(api, "ana-test", "Check my tasks")
    asst_tok = asst_attempt["token"]
    counsel_on(api)
    post(api, "tasks", {"owner": "rules-owner", "title": "Check rule", "body": "Review."})
    counsel_tok = counsel_run(api)[1]["token"]
    return {
        "owner": "ana-test",
        "admin": "ben-test",
        "member": "cara-test",
        "bot": plain_tok,
        "code_bot": code_tok,
        "feature_bot": feature_tok,
        "agent": agent_tok,
        "botops": botops_tok,
        "assistant": asst_tok,
        "counsel": counsel_tok,
    }


def _http_tools(api, token):
    return rpc(api, "tools/list", token=token)["result"]["tools"]


def _local_tools(api, token):
    bridge = _LocalBridgeApi(api, token)
    protocol = hubtools.Protocol(bridge, api_error=APIError, local=True)
    return protocol.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"]


def test_pack_definitions_and_caps():
    counts = Counter(t["pack"] for t in hubtools.TOOLS)
    assert set(counts) == hubtools.PACKS
    assert counts["core"] <= 40
    for pack, count in counts.items():
        if pack not in ("core", "unlisted"):
            assert 0 < count <= 25, (pack, count)
    assert hubtools.BY_NAME["tico_api"]["pack"] == "unlisted"
    assert hubtools.BY_NAME["tico_find"]["pack"] == "core"
    assert hubtools.BY_NAME["tico_call"]["pack"] == "core"
    # Everyday code-agent tools stay explicitly in the code pack.
    code_tools = {t["name"] for t in hubtools.TOOLS if t["pack"] == "code"}
    assert {
        "tico_task_worktree_add",
        "tico_task_worktree_attach",
        "tico_task_queue",
        "tico_task_release",
        "tico_tag_update",
    } <= code_tools
    for dropped in (
        "tico_bot_app_view",
        "tico_tool_guide_write",
        "tico_tool_mine_add",
        "tico_tool_mine_remove",
        "tico_pin_update",
    ):
        assert hubtools.BY_NAME[dropped]["pack"] == "unlisted", dropped
    # Local-only tools follow their pack like any other tool.
    assert hubtools.BY_NAME["tico_bot_app_shot"]["local"] is True
    assert hubtools.BY_NAME["tico_bot_app_shot"]["pack"] == "code"
    assert hubtools.BY_NAME["tico_task_worktree_add"]["local"] is True
    assert hubtools.BY_NAME["tico_task_worktree_attach"]["local"] is True
    assert hubtools.BY_NAME["tico_bot_copy"]["local"] is True
    assert hubtools.BY_NAME["tico_bot_copy"]["pack"] == "ops"
    assert hubtools.BY_NAME["tico_doc_fetch"]["local"] is True
    assert hubtools.BY_NAME["tico_doc_fetch"]["pack"] == "unlisted"
    with pytest.raises(ValueError, match="Unknown tool pack"):
        hubtools.tool("tico_test_bad_pack", "desc", {}, pack="nonsense")


def test_every_packed_tool_is_listed_to_at_least_one_caller_in_short_mode():
    """No non-unlisted pack holds a dead tool that none of the pack's short-mode callers can see."""
    callers = (
        ("owner", ""),
        ("admin", ""),
        ("member", ""),
        ("agent", ""),
        ("bot", ""),
        ("bot", hubtools.DEVELOPER),
        ("bot", hubtools.FEATURE),
        ("botops", ""),
    )
    listed_by_caller = [
        (set(packs), {t["name"] for t in hubtools.listing(True, kind, profile, packs=packs)})
        for kind, profile in callers
        if (packs := MCP.packs_for_caller(kind, profile)) is not None
    ]
    unseen = [
        (t["name"], t["pack"])
        for t in hubtools.TOOLS
        if t["pack"] != "unlisted"
        and not any(t["pack"] in packs and t["name"] in names for packs, names in listed_by_caller)
    ]
    assert not unseen, f"Packed tools invisible to every caller receiving their pack: {unseen}"


def test_every_tool_named_in_mcp_instructions_is_listed_to_people_in_short_mode():
    """Every `tico_*` tool named in MCP initialize instructions is listed to each person kind it is offered to."""
    named = sorted(set(re.findall(r"\btico_[a-z0-9_]+\b", INSTRUCTIONS)))
    assert named and all(n in hubtools.BY_NAME for n in named)
    for kind in ("owner", "admin", "member"):
        packs = MCP.packs_for_caller(kind)
        assert packs == ["core", "people"]
        for local in (False, True):
            listed = {t["name"] for t in hubtools.listing(local, kind, packs=packs)}
            missing = [n for n in named if kind in hubtools.offered_to(hubtools.BY_NAME[n]) and n not in listed]
            assert not missing, (kind, local, missing)


def test_tool_listing_storage_defaults_and_error_propagation(company):
    db_path = company.settings.db_path
    assert _stored_tool_listing(db_path) is None
    with company.read() as c:
        assert MCP.tool_listing_mode(c) == "full"
    assert _stored_tool_listing(db_path) is None  # reading writes nothing

    for bad in ("", "SHORT", "compact", "123"):
        with company.transaction() as c:
            c.execute(
                "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (MCP.TOOL_LISTING_KEY, bad),
            )
        with company.read() as c:
            assert MCP.tool_listing_mode(c) == "full", bad

    # Database errors propagate rather than silently reading as "full".
    with closing(sqlite3.connect(":memory:")) as empty:
        with pytest.raises(sqlite3.OperationalError):
            MCP.tool_listing_mode(empty)

    with company.transaction() as c:
        with pytest.raises(ValueError, match="Unknown tool listing mode"):
            MCP.set_tool_listing_mode(c, "compact", "human:ana")
        assert MCP.set_tool_listing_mode(c, "short", "human:ana") == "short"
    assert _stored_tool_listing(db_path) == "short"


def test_tool_listing_route_permissions_and_audit(api, agent_ops):
    callers = _setup_callers(api, agent_ops)
    db_path = api.app.state.store.settings.db_path

    # Default is full and reading writes nothing.
    for person in ("owner", "admin"):
        r = api.get("/api/v2/settings/tool-listing", headers=headers(callers[person]))
        assert r.status_code == 200 and r.json() == {"mode": "full", "cli_only": []}
    assert _stored_tool_listing(db_path) is None
    assert _stored_tool_listing(db_path, MCP.TOOL_LISTING_CLI_ONLY_KEY) is None

    # Member, agents, Agent Ops (direct and acting for an owner), Rules Owner, and Assistant are refused.
    for role in ("member", "bot", "code_bot", "agent", "botops", "counsel", "assistant"):
        rg = api.get("/api/v2/settings/tool-listing", headers=headers(callers[role]))
        assert rg.status_code == 403, (role, rg.status_code, rg.text)
        rp = api.put("/api/v2/settings/tool-listing", json={"mode": "short"}, headers=headers(callers[role]))
        assert rp.status_code == 403, (role, rp.status_code, rp.text)
    delegated_headers = {**headers(callers["botops"]), "X-Tico-On-Behalf-Of": "turn"}
    rp_delegated = api.put("/api/v2/settings/tool-listing", json={"mode": "short"}, headers=delegated_headers)
    assert rp_delegated.status_code == 403, (rp_delegated.status_code, rp_delegated.text)
    assert _stored_tool_listing(db_path) is None

    # Invalid values are refused with 422.
    for bad in ({}, {"mode": "compact"}, {"mode": "short", "extra": True}):
        r = api.put("/api/v2/settings/tool-listing", json=bad, headers=headers(callers["owner"]))
        assert r.status_code == 422, (bad, r.status_code, r.text)

    # Admin enables short mode; owner reads and switches back to full; both changes emit audit events.
    r_on = api.put("/api/v2/settings/tool-listing", json={"mode": "short"}, headers=headers(callers["admin"]))
    assert r_on.status_code == 200 and r_on.json() == {"mode": "short", "cli_only": []}
    assert api.get("/api/v2/settings/tool-listing", headers=headers(callers["owner"])).json() == {
        "mode": "short",
        "cli_only": [],
    }

    r_off = api.put("/api/v2/settings/tool-listing", json={"mode": "full"}, headers=headers(callers["owner"]))
    assert r_off.status_code == 200 and r_off.json() == {"mode": "full", "cli_only": []}
    assert _stored_tool_listing(db_path, MCP.TOOL_LISTING_CLI_ONLY_KEY) is None

    with api.app.state.store.read() as c:
        events = [
            (r[0], json.loads(r[1]))
            for r in c.execute(
                "SELECT actor, detail FROM events WHERE action='settings.tool_listing' ORDER BY rowid"
            ).fetchall()
        ]
    assert events == [
        ("human:ben", {"before": "full", "after": "short"}),
        ("human:ana", {"before": "short", "after": "full"}),
    ]


def test_switch_off_and_on_both_doors(api, agent_ops):
    callers = _setup_callers(api, agent_ops)

    # 1. Switch off (key missing): every caller gets tool_packs=null and byte-identical listings on both doors.
    expected_full_http = {}
    expected_full_local = {}
    for label, tok in callers.items():
        me = get(api, "me", token=tok)
        assert "tool_packs" in me and me["tool_packs"] is None, (label, me)
        if label == "code_bot":
            assert me["tool_profile"] == "developer"
        elif label == "feature_bot":
            assert me["tool_profile"] == "feature"
        else:
            assert "tool_profile" not in me

        kind = me["kind"]
        profile = me.get("tool_profile")
        ref_http = hubtools.listing(False, kind, profile)
        ref_local = hubtools.listing(True, kind, profile)
        got_http = _http_tools(api, tok)
        got_local = _local_tools(api, tok)
        assert json.dumps(got_http, sort_keys=True) == json.dumps(ref_http, sort_keys=True), label
        assert json.dumps(got_local, sort_keys=True) == json.dumps(ref_local, sort_keys=True), label
        expected_full_http[label] = got_http
        expected_full_local[label] = got_local

    # Explicitly setting mode="full" stays byte-identical too.
    assert (
        api.put("/api/v2/settings/tool-listing", json={"mode": "full"}, headers=headers("ana-test")).status_code == 200
    )
    for label, tok in callers.items():
        assert json.dumps(_http_tools(api, tok), sort_keys=True) == json.dumps(
            expected_full_http[label], sort_keys=True
        )
        assert json.dumps(_local_tools(api, tok), sort_keys=True) == json.dumps(
            expected_full_local[label], sort_keys=True
        )

    # 2. Switch on ("short"): exact packs per caller on /me and both MCP doors.
    assert (
        api.put("/api/v2/settings/tool-listing", json={"mode": "short"}, headers=headers("ana-test")).status_code == 200
    )
    expected_packs = {
        "owner": ["core", "people"],
        "admin": ["core", "people"],
        "member": ["core", "people"],
        "bot": ["core"],
        "code_bot": ["core", "code"],
        "feature_bot": ["core", "code", "feature"],
        "agent": ["core"],
        "botops": ["core", "ops"],
        "assistant": None,
        "counsel": None,
    }
    for label, tok in callers.items():
        me = get(api, "me", token=tok)
        packs = expected_packs[label]
        assert me["tool_packs"] == packs, (label, me)
        if label == "code_bot":
            assert me["tool_profile"] == "developer"
        elif label == "feature_bot":
            assert me["tool_profile"] == "feature"

        got_http = _http_tools(api, tok)
        got_local = _local_tools(api, tok)
        if packs is None:
            assert json.dumps(got_http, sort_keys=True) == json.dumps(expected_full_http[label], sort_keys=True), label
            assert json.dumps(got_local, sort_keys=True) == json.dumps(expected_full_local[label], sort_keys=True), (
                label
            )
        else:
            ref_http = hubtools.listing(False, me["kind"], me.get("tool_profile"), packs=packs)
            ref_local = hubtools.listing(True, me["kind"], me.get("tool_profile"), packs=packs)
            assert json.dumps(got_http, sort_keys=True) == json.dumps(ref_http, sort_keys=True), label
            assert json.dumps(got_local, sort_keys=True) == json.dumps(ref_local, sort_keys=True), label
            http_names = {t["name"] for t in got_http}
            local_names = {t["name"] for t in got_local}
            assert {"tico_find", "tico_call"} <= http_names, label
            assert {"tico_find", "tico_call"} <= local_names, label
            assert "tico_api" not in http_names and "tico_api" not in local_names, label

    # Local-only tools follow their pack: in pack -> listed on local door only; unlisted -> never listed.
    code_http_names = {t["name"] for t in _http_tools(api, callers["code_bot"])}
    code_local_names = {t["name"] for t in _local_tools(api, callers["code_bot"])}
    assert "tico_bot_app_shot" in code_local_names and "tico_bot_app_shot" not in code_http_names
    assert "tico_doc_fetch" not in code_local_names

    ops_http_names = {t["name"] for t in _http_tools(api, callers["botops"])}
    ops_local_names = {t["name"] for t in _local_tools(api, callers["botops"])}
    assert {"tico_bot_copy", "tico_skill_copy"} <= ops_local_names
    assert not ({"tico_bot_copy", "tico_skill_copy"} & ops_http_names)

    # 3. Tools outside the short listing still run by name and through tico_call (both doors).
    plain_http_names = {t["name"] for t in _http_tools(api, callers["bot"])}
    assert "tico_computer_list" not in plain_http_names
    err_direct, res_direct = call(api, "tico_computer_list", {}, token=callers["bot"])
    assert not err_direct and isinstance(res_direct, dict), res_direct
    err_bridge, res_bridge = call(
        api, "tico_call", {"tool": "tico_computer_list", "arguments": {}}, token=callers["bot"]
    )
    assert not err_bridge and res_bridge == res_direct

    local_protocol = hubtools.Protocol(_LocalBridgeApi(api, callers["bot"]), api_error=APIError, local=True)
    local_listed = {
        t["name"]
        for t in local_protocol.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"][
            "tools"
        ]
    }
    assert "tico_computer_list" not in local_listed
    r_direct = local_protocol.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "tico_computer_list", "arguments": {}}}
    )
    r_bridge = local_protocol.handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "tico_call", "arguments": {"tool": "tico_computer_list", "arguments": {}}},
        }
    )
    assert r_direct["result"]["isError"] is False and r_bridge["result"]["isError"] is False
    assert r_bridge["result"]["structuredContent"] == r_direct["result"]["structuredContent"]


def test_local_protocol_reads_packs_once_per_session_and_recovers_from_me_failure(api):
    # Open a local session for an owner while mode is full; toggling to short does not mutate the live session.
    bridge = _LocalBridgeApi(api, "ana-test")
    session = hubtools.Protocol(bridge, api_error=APIError, local=True)
    first = session.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"]
    assert len(first) > 400 and bridge.me_reads == 1

    assert (
        api.put("/api/v2/settings/tool-listing", json={"mode": "short"}, headers=headers("ana-test")).status_code == 200
    )
    second = session.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})["result"]["tools"]
    assert second == first and bridge.me_reads == 1

    # A new session started after the switch picks up the short listing in one /me read.
    fresh_bridge = _LocalBridgeApi(api, "ana-test")
    fresh = hubtools.Protocol(fresh_bridge, api_error=APIError, local=True)
    short = fresh.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"]
    assert {t["name"] for t in short} == {t["name"] for t in hubtools.listing(True, "owner", packs=("core", "people"))}
    assert fresh_bridge.me_reads == 1

    # One transient /me failure followed by success gives the scoped list in the same tools/list call,
    # and after that success the listing stays pinned for the rest of the session.
    class _TransientMeApi:
        def __init__(self, failures, payload):
            self.remaining_failures = failures
            self.payload = payload
            self.me_reads = 0

        def get(self, path, /, **query):
            if path == "me":
                self.me_reads += 1
                if self.remaining_failures > 0:
                    self.remaining_failures -= 1
                    raise APIError("unavailable", "Service Unavailable", status=503, retryable=True)
                return self.payload
            if path == "config":
                return {"features": {}}
            return {}

    dev_api = _TransientMeApi(1, {"kind": "bot", "tool_profile": "developer", "tool_packs": None})
    dev_protocol = hubtools.Protocol(dev_api, api_error=APIError, local=True)
    dev_first = dev_protocol.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"][
        "tools"
    ]
    assert {t["name"] for t in dev_first} == {t["name"] for t in hubtools.listing(True, "bot", "developer")}
    assert dev_api.me_reads == 2
    dev_api.payload = {"kind": "bot", "tool_profile": "", "tool_packs": ["core"]}
    dev_second = dev_protocol.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})["result"][
        "tools"
    ]
    assert dev_second == dev_first and dev_api.me_reads == 2

    owner_api = _TransientMeApi(1, {"kind": "owner", "tool_packs": ["core"]})
    owner_protocol = hubtools.Protocol(owner_api, api_error=APIError, local=True)
    owner_first = owner_protocol.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"][
        "tools"
    ]
    assert {t["name"] for t in owner_first} == {t["name"] for t in hubtools.listing(True, "owner", packs=("core",))}
    assert owner_api.me_reads == 2
    owner_api.payload = {"kind": "owner", "tool_packs": None}
    owner_second = owner_protocol.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})["result"][
        "tools"
    ]
    assert owner_second == owner_first and owner_api.me_reads == 2

    # Sustained /me outage returns the unscoped list (never an error) and recovers once /me comes back.
    outage_api = _TransientMeApi(10, {"kind": "owner", "tool_packs": ["core"]})
    outage_protocol = hubtools.Protocol(outage_api, api_error=APIError, local=True)
    during = outage_protocol.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"][
        "tools"
    ]
    assert len(during) > 400 and outage_protocol.packs() is None
    outage_api.remaining_failures = 0
    recovered = outage_protocol.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})["result"][
        "tools"
    ]
    assert {t["name"] for t in recovered} == {t["name"] for t in hubtools.listing(True, "owner", packs=("core",))}


def test_cli_only_storage_defaults_warnings_and_error_propagation(company, caplog):
    db_path = company.settings.db_path
    assert _stored_tool_listing(db_path, MCP.TOOL_LISTING_CLI_ONLY_KEY) is None
    with company.read() as c:
        assert MCP.tool_listing_cli_only(c) == []
    assert _stored_tool_listing(db_path, MCP.TOOL_LISTING_CLI_ONLY_KEY) is None  # reading writes nothing

    for bad in ("", "not-json", "{}", "123", "[123]", '["ops"]', '["bot:"]', '["human:ana"]'):
        with company.transaction() as c:
            c.execute(
                "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (MCP.TOOL_LISTING_CLI_ONLY_KEY, bad),
            )
        caplog.clear()
        with caplog.at_level("WARNING", logger="tico.mcp"), company.read() as c:
            assert MCP.tool_listing_cli_only(c) == [], bad
        assert any(MCP.TOOL_LISTING_CLI_ONLY_KEY in r.message for r in caplog.records), bad

    with closing(sqlite3.connect(":memory:")) as empty:
        with pytest.raises(sqlite3.OperationalError):
            MCP.tool_listing_cli_only(empty)


def test_cli_only_route_refusals_keep_on_mode_put_and_audit(api, agent_ops):
    callers = _setup_callers(api, agent_ops)

    # Prepare one paused agent, one archived agent, and 11 active agents for the cap check.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='paused' WHERE id='doc-updater'")
        c.execute(
            "INSERT INTO bots (id, slug, display_name, state, created_at) VALUES ('retired', 'retired', 'Retired', 'archived', '2026-01-01T00:00:00Z')"
        )
        for i in range(11):
            bid = f"cli-agent-{i}"
            c.execute(
                "INSERT INTO bots (id, slug, display_name, state, created_at) VALUES (?, ?, ?, 'active', '2026-01-01T00:00:00Z')",
                (bid, bid, f"Agent {i}"),
            )

    # Refusals: missing/inactive/non-agent ids, protected agents, non-list/non-str, over 10 cap.
    refused = [
        {"cli_only": "bot:ops"},
        {"cli_only": [123]},
        {"cli_only": ["ops"]},
        {"cli_only": ["human:ana"]},
        {"cli_only": ["bot:"]},
        {"cli_only": ["bot:does-not-exist"]},
        {"cli_only": ["bot:doc-updater"]},
        {"cli_only": ["bot:retired"]},
        {"cli_only": ["bot:assistant"]},
        {"cli_only": ["bot:rules-owner"]},
        {"cli_only": ["bot:botops"]},
        {"cli_only": [f"bot:cli-agent-{i}" for i in range(11)]},
        {"mode": "short", "cli_only": ["bot:does-not-exist"]},
    ]
    for bad in refused:
        r = api.put("/api/v2/settings/tool-listing", json=bad, headers=headers(callers["owner"]))
        assert r.status_code == 422, (bad, r.status_code, r.text)
    # Failed combined PUT did not partially write mode.
    assert api.get("/api/v2/settings/tool-listing", headers=headers(callers["owner"])).json() == {
        "mode": "full",
        "cli_only": [],
    }

    # Setting cli_only deduplicates and preserves mode; PUT mode alone keeps cli_only; [] clears it.
    r_set = api.put(
        "/api/v2/settings/tool-listing", json={"cli_only": ["bot:ops", "bot:ops"]}, headers=headers(callers["owner"])
    )
    assert r_set.status_code == 200 and r_set.json() == {"mode": "full", "cli_only": ["bot:ops"]}

    r_mode = api.put("/api/v2/settings/tool-listing", json={"mode": "short"}, headers=headers(callers["admin"]))
    assert r_mode.status_code == 200 and r_mode.json() == {"mode": "short", "cli_only": ["bot:ops"]}
    assert api.get("/api/v2/settings/tool-listing", headers=headers(callers["owner"])).json() == {
        "mode": "short",
        "cli_only": ["bot:ops"],
    }

    r_clear = api.put("/api/v2/settings/tool-listing", json={"cli_only": []}, headers=headers(callers["owner"]))
    assert r_clear.status_code == 200 and r_clear.json() == {"mode": "short", "cli_only": []}

    with api.app.state.store.read() as c:
        events = [
            (r[0], r[1], json.loads(r[2]))
            for r in c.execute(
                "SELECT actor, target, detail FROM events WHERE action='settings.tool_listing' ORDER BY rowid"
            ).fetchall()
        ]
    assert events == [
        ("human:ana", MCP.TOOL_LISTING_CLI_ONLY_KEY, {"before": [], "after": ["bot:ops"]}),
        ("human:ben", MCP.TOOL_LISTING_KEY, {"before": "full", "after": "short"}),
        ("human:ana", MCP.TOOL_LISTING_CLI_ONLY_KEY, {"before": ["bot:ops"], "after": []}),
    ]


def test_cli_only_both_doors_full_and_short_modes_and_call_by_name(api, agent_ops):
    callers = _setup_callers(api, agent_ops)

    # Baseline with empty default: byte-identical for every caller.
    baseline_http = {label: _http_tools(api, tok) for label, tok in callers.items()}
    baseline_local = {label: _local_tools(api, tok) for label, tok in callers.items()}

    # Put a plain agent ("ops"), a developer-profile agent ("finance"), and the Hermes host bot on cli_only.
    # The Hermes caller is kind="agent" (not "bot"), so it must stay unaffected.
    hermes_actor = get(api, "me", token=callers["agent"])["actor"]
    r = api.put(
        "/api/v2/settings/tool-listing",
        json={"cli_only": ["bot:ops", "bot:finance", hermes_actor]},
        headers=headers(callers["owner"]),
    )
    assert r.status_code == 200

    # 1. Full mode: listed kind="bot" agents get tool_packs=[] on /me and [] on both doors; everyone else is unchanged.
    for label in ("bot", "code_bot"):
        me = get(api, "me", token=callers[label])
        assert me["tool_packs"] == [] and me["tool_packs"] is not None, (label, me)
        assert _http_tools(api, callers[label]) == [], label
        assert _local_tools(api, callers[label]) == [], label
    for label in ("owner", "admin", "member", "feature_bot", "agent", "botops", "assistant", "counsel"):
        me = get(api, "me", token=callers[label])
        assert me["tool_packs"] is None, (label, me)
        assert json.dumps(_http_tools(api, callers[label]), sort_keys=True) == json.dumps(
            baseline_http[label], sort_keys=True
        ), label
        assert json.dumps(_local_tools(api, callers[label]), sort_keys=True) == json.dumps(
            baseline_local[label], sort_keys=True
        ), label

    # 2. Short mode (PUT mode alone keeps cli_only): cli_only bots still get []; others get their short packs.
    assert (
        api.put("/api/v2/settings/tool-listing", json={"mode": "short"}, headers=headers(callers["owner"])).status_code
        == 200
    )
    for label in ("bot", "code_bot"):
        assert get(api, "me", token=callers[label])["tool_packs"] == [], label
        assert _http_tools(api, callers[label]) == [], label
        assert _local_tools(api, callers[label]) == [], label
    assert get(api, "me", token=callers["feature_bot"])["tool_packs"] == ["core", "code", "feature"]
    assert get(api, "me", token=callers["agent"])["tool_packs"] == ["core"]
    assert len(_http_tools(api, callers["agent"])) > 0 and len(_local_tools(api, callers["agent"])) > 0

    # 3. Calls by name still run through both doors even when tools/list is [].
    err_http, res_http = call(api, "tico_computer_list", {}, token=callers["bot"])
    assert not err_http and isinstance(res_http, dict), res_http

    local_bridge = _LocalBridgeApi(api, callers["bot"])
    local_proto = hubtools.Protocol(local_bridge, api_error=APIError, local=True)
    assert (
        local_proto.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})["result"]["tools"] == []
    )
    assert local_bridge.me_reads == 1
    r_local_call = local_proto.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "tico_computer_list", "arguments": {}}}
    )
    assert r_local_call["result"]["isError"] is False
    assert r_local_call["result"]["structuredContent"] == res_http
    reads_after_call = local_bridge.me_reads

    # 4. Clearing cli_only to [] leaves the already-open local session pinned at [] (once per session),
    # while a new session gets its full listing back byte-identically.
    assert (
        api.put(
            "/api/v2/settings/tool-listing", json={"mode": "full", "cli_only": []}, headers=headers(callers["owner"])
        ).status_code
        == 200
    )
    assert (
        local_proto.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})["result"]["tools"] == []
    )
    assert local_bridge.me_reads == reads_after_call
    for label, tok in callers.items():
        assert json.dumps(_http_tools(api, tok), sort_keys=True) == json.dumps(baseline_http[label], sort_keys=True), (
            label
        )
        assert json.dumps(_local_tools(api, tok), sort_keys=True) == json.dumps(
            baseline_local[label], sort_keys=True
        ), label
