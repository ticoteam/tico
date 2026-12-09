"""`tools/list` offers each caller the tools it can use, by role and kind; a hidden tool is refused if it is called anyway."""

from backend.tests.helpers.agents import credential, hermes_bot
from backend.tests.helpers.api import assign, claim, get, headers, post, ready, runner, setup_attempt  # noqa: F401
from backend.tests.helpers.member_bots import agent_ops, turn  # noqa: F401
from backend.tests.helpers.mcp import call, rpc
from clients import hubtools

AGENT_OPS_ONLY = {"tico_credential_set", "tico_message_redact", "tico_support_file"}
HUMANS_ONLY = {
    "tico_brief",
    "tico_bot_recent",
    "tico_inbox_show",
    "tico_inbox_mark",
    "tico_inbox_rules_set",
    "tico_proposal_decide",
    "tico_assistant_read",
    "tico_assistant_send",
    "tico_changelog_list",
    "tico_changelog_mark_read",
}
BOTS_ONLY = {"tico_update_create", "tico_file_publish", "tico_file_link"}


def offered(api, token):
    return {t["name"] for t in rpc(api, "tools/list", token=token)["result"]["tools"]}


def test_each_caller_is_offered_only_the_tools_it_can_use(api, agent_ops):
    hermes_bot(api)
    lists = {
        "owner": offered(api, "ana-test"),
        "admin": offered(api, "ben-test"),
        "member": offered(api, "cara-test"),
        "agent": offered(api, credential(api)["token"]),
    }
    # An agent Tico runs is listed nothing (it works through the `tico` CLI), so its offer is read from the kind.
    for who, token in (
        ("bot", setup_attempt(api, "ops")[2]["token"]),
        ("botops", turn(api, agent_ops, person="ana-test")["token"]),
    ):
        assert offered(api, token) == set(), who
        lists[who] = {t["name"] for t in hubtools.listing(kind=who)}
    me = get(api, "me", token="cara-test")
    assert me["kind"] == "member" and get(api, "me", token="ben-test")["kind"] == "admin"
    everything = {n for n, t in hubtools.BY_NAME.items() if not t["local"]}
    for who, names in lists.items():
        assert names < everything, who  # nobody is offered every tool
        # The Assistant's own: offered to bots (its background run is a bot, and a listing cannot tell it apart), and the
        # server refuses a `for` from any bot but the Assistant (backend/assistant.py `propose`, `morning`).
        assert not {"tico_assistant_propose", "tico_assistant_morning"} & names or who == "bot", who
        assert {"tico_whoami", "tico_task_list", "tico_message_send", "tico_doc_search", "tico_sql"} <= names, who
    for who in ("owner", "admin", "member"):
        assert HUMANS_ONLY <= lists[who] and not BOTS_ONLY & lists[who] and not AGENT_OPS_ONLY & lists[who], who
    for who in ("bot", "agent"):
        assert BOTS_ONLY <= lists[who] and not HUMANS_ONLY & lists[who] and not AGENT_OPS_ONLY & lists[who], who
    assert all("tico_external_sync" in lists[role] for role in ("owner", "admin", "member"))
    # Bots are offered it; the server lets only one with Create product repositories use it (test_bot_product_repos).
    assert all("tico_repo_product_create" in lists[who] for who in ("owner", "bot", "botops"))
    assert all("tico_repo_product_create" not in lists[who] for who in ("admin", "member", "agent"))
    assert {"tico_api", "tico_bot_update"} <= lists["member"]
    # A bot asks for its own credential (a card in its chat or task thread); people store one in Credentials.
    assert all("tico_credential_request" in lists[who] for who in ("bot", "botops"))
    assert all("tico_credential_request" not in lists[who] for who in ("owner", "admin", "member", "agent"))
    assert AGENT_OPS_ONLY <= lists["botops"] and BOTS_ONLY <= lists["botops"] and not HUMANS_ONLY & lists["botops"]
    assert lists["bot"] < lists["owner"] | lists["bot"] and len(lists["bot"]) < len(lists["botops"])


def test_a_tool_that_is_not_offered_is_refused_when_it_is_called(api, agent_ops):
    token = setup_attempt(api, "ops")[2]["token"]
    err, out = call(api, "tico_api", {"method": "GET", "path": "me"}, token=token)
    assert err and out["error"] == "forbidden" and "not available" in out["detail"]
    err, out = call(api, "tico_inbox_show", {}, token=token)
    assert err and out["error"] == "forbidden"
    err, out = call(api, "tico_bot_update", {"slug": "ops", "status": "paused"}, token="cara-test")
    assert err and out["error"] == "forbidden"
    err, out = call(api, "tico_update_create", {"body": "- Did a thing"}, token="ana-test")
    assert err and out["error"] == "forbidden"
    # And the server still refuses what the list does not: a bot cannot register a bot however the call is made.
    r = api.post("/api/v2/bots/register", json={"slug": "x", "display_name": "X"}, headers=headers(token))
    assert r.status_code == 403


def test_the_assistant_is_offered_reads_its_own_writes_and_its_proposal_tool():
    names = {t["name"] for t in hubtools.listing(kind="assistant")}
    assert "tico_assistant_propose" in names and "tico_task_create" in names and "tico_health_check" in names
    # The Assistant's listing stays short (ASSISTANT_TOOLS); person-only tools like tico_sql stay off the listing
    # and are refused at the server's gate, while agents-only tools like tico_update_create are never offered.
    assert "tico_sql" not in names
    assert "tico_message_send" in names and "tico_update_create" not in names
    assert "assistant" not in hubtools.offered_to(hubtools.BY_NAME["tico_update_create"])
    assert {t["name"] for t in hubtools.listing()} >= names  # no kind: everything, the server decides
