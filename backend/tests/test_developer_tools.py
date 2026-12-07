"""The developer tool list (clients/commands/_access.py DEVELOPER_TOOLS, backend/mcp.py tool_profile): a code bot's MCP
server lists only the tools a code bot uses. A Feature Owner writes code too: it gets the feature list (FEATURE_TOOLS),
the developer list plus the product tools. A bot is a code bot by the template it names, which an install keeps after
the catalog stops shipping it."""

from backend import bot_settings as BS
from backend import mcp as MCP
from backend.auth import Identity
from backend.tests.helpers.api import headers
from clients import hubtools


def test_every_developer_tool_is_a_tool_a_bot_is_offered():
    tools = {t["name"]: t for t in hubtools.TOOLS}
    assert hubtools.DEVELOPER_TOOLS <= hubtools.FEATURE_TOOLS <= set(tools)
    assert all("bot" in hubtools.offered_to(tools[n]) for n in hubtools.FEATURE_TOOLS - hubtools.DEVELOPER_TOOLS)
    # A person-only tool named in a skill (a person turns the app view on) stays a person's; everything else a bot gets.
    assert {n for n in hubtools.DEVELOPER_TOOLS if "bot" not in hubtools.offered_to(tools[n])} == {"tico_bot_app_view"}


def test_the_developer_listing_is_a_small_part_of_the_bots():
    full = hubtools.listing(True, "bot")
    dev = hubtools.listing(True, "bot", hubtools.DEVELOPER)
    assert {t["name"] for t in dev} == hubtools.DEVELOPER_TOOLS & {t["name"] for t in full}
    assert len(dev) * 8 < len(full)
    feature = hubtools.listing(True, "bot", hubtools.FEATURE)
    assert {t["name"] for t in feature} == hubtools.FEATURE_TOOLS & {t["name"] for t in full}
    assert len(feature) * 8 < len(full)
    assert hubtools.listing(True, "bot", "") == full  # no profile: the whole list
    assert hubtools.listing(True, "bot", "a-newer-profile") == full  # one this client does not know: the whole list


class FakeApi:
    def __init__(self, me):
        self.me, self.calls = me, 0

    def get(self, path, **query):
        assert path == "me"
        self.calls += 1
        return self.me


def _names(protocol):
    reply = protocol.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    return {t["name"] for t in reply["result"]["tools"]}


def test_the_mcp_server_lists_the_developer_tools_for_a_code_bot_and_still_runs_others():
    api = FakeApi({"kind": "bot", "tool_profile": "developer"})
    protocol = hubtools.Protocol(api, local=True)
    assert _names(protocol) == hubtools.DEVELOPER_TOOLS - {"tico_bot_app_view"}
    assert api.calls == 1  # `GET /me` once, for the kind and the profile
    # A tool off the list still runs when the caller's kind allows it: only the listing is smaller.
    reply = protocol.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "tico_kpi_show", "arguments": {}}}
    )
    assert "forbidden" not in str(reply)
    # Everyone else keeps the whole list; a profile only applies to a bot.
    assert len(_names(hubtools.Protocol(FakeApi({"kind": "bot"}), local=True))) > 400
    assert len(_names(hubtools.Protocol(FakeApi({"kind": "owner", "tool_profile": "developer"}), local=True))) > 400


def test_me_says_which_bots_get_the_developer_list(api):
    with api.app.state.store.transaction() as c:
        ids = [r[0] for r in c.execute("SELECT id FROM bots ORDER BY id")]
        BS.update(c, ids[0], {"template": "builder"})
        BS.update(c, ids[1], {"template": "librarian"})
        BS.update(c, ids[2], {"template": "feature-owner"})
        auth = api.app.state.auth
        assert MCP.tool_profile(c, auth, Identity(f"bot:{ids[0]}", "bot")) == "developer"
        assert MCP.tool_profile(c, auth, Identity(f"bot:{ids[1]}", "bot")) == ""
        assert MCP.tool_profile(c, auth, Identity(f"bot:{ids[2]}", "bot")) == "feature"
        assert MCP.tool_profile(c, auth, Identity("human:ana", "owner")) == ""
    me = api.get("/api/v2/me", headers=headers()).json()
    assert "tool_profile" not in me


def test_a_code_bots_own_turn_is_offered_the_developer_list_over_http(api):
    from backend.tests.helpers.api import get, setup_attempt
    from backend.tests.helpers.mcp import rpc

    token = setup_attempt(api, "ops")[2]["token"]
    full = {t["name"] for t in rpc(api, "tools/list", token=token)["result"]["tools"]}
    assert "tool_profile" not in get(api, "me", token=token) and len(full) > 400
    with api.app.state.store.transaction() as c:
        BS.update(c, "ops", {"template": "builder"})
    assert get(api, "me", token=token)["tool_profile"] == "developer"
    dev = {t["name"] for t in rpc(api, "tools/list", token=token)["result"]["tools"]}
    assert dev == hubtools.DEVELOPER_TOOLS & full


def test_a_developer_is_offered_the_automation_create_and_get_tools():
    dev_names = {t["name"] for t in hubtools.listing(True, "bot", hubtools.DEVELOPER)}
    feature_names = {t["name"] for t in hubtools.listing(True, "bot", hubtools.FEATURE)}
    assert {"tico_automation_create", "tico_automation_get", "tico_find", "tico_call"} <= dev_names
    assert {"tico_find", "tico_call"} <= feature_names
