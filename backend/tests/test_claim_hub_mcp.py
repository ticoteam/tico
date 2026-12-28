"""An agent Tico runs is listed no MCP tools (backend/mcp.py packs_for_caller), so its claim says `hub_mcp: false` and
its runner starts no Tico MCP server for the turn (runner-rs/src/env.rs hub_mcp_switch). Every turn whose caller is
listed tools (the Rules Owner, the Assistant in a person's own chat) omits it, and its runner starts the server as
before. The claim decides it as the turn's token resolves on `GET /me`, which is what the server lists from."""

from backend.store import H
from backend.tests.helpers.api import assign, claim, get, post, ready, runner
from backend.tests.helpers.assistant import assistant_turn
from backend.tests.helpers.counsel import counsel_on
from backend.tests.helpers.member_bots import agent_ops, turn  # noqa: F401  (fixture)


def listed(api, attempt):
    """(the claim's `hub_mcp`, what its token's `GET /me` says): its caller kind and tool packs."""
    me = get(api, "me", attempt["token"])
    return attempt.get("hub_mcp"), me["kind"], me["tool_packs"]


def test_an_agent_turn_starts_no_hub_mcp_server(api):
    r = runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    post(api, "chat/ops", {"text": "Tidy your mail instructions"}, token="ana-test")
    assert listed(api, claim(api, r, "ops")) == (False, "bot", [])


def test_an_agent_ops_turn_starts_no_hub_mcp_server(api, agent_ops):  # noqa: F811  (fixture)
    assert listed(api, turn(api, agent_ops, person="ana-test")) == (False, "botops", [])


def test_a_rules_owner_turn_keeps_its_hub_mcp_server(api):
    counsel_on(api)
    r = runner(api)
    assign(api, r, H.RULES_OWNER)
    ready(api, r, [H.RULES_OWNER])
    post(api, "rules/ask", {"question": "Can I record customer calls?"}, token="ana-test")
    assert listed(api, claim(api, r, H.RULES_OWNER)) == (None, "counsel", None)


def test_the_assistant_in_a_persons_own_chat_keeps_its_hub_mcp_server(api):
    _, attempt = assistant_turn(api, "ana-test")
    assert listed(api, attempt) == (None, "assistant", None)


def test_an_assistant_turn_nobody_asked_for_in_their_chat_acts_as_the_bot_and_starts_none(api):
    """A wake in the person's room they did not send (a notice) runs as the Assistant bot, which is listed nothing."""
    r, first = assistant_turn(api, "ana-test")
    post(api, f"attempts/{first['id']}/started", {"thread_id": "turn-1"}, token=r["token"])
    done = post(
        api, f"attempts/{first['id']}/complete", {"outcome": "completed", "last_seq": 0, "text": "Done."}, r["token"]
    )
    with api.app.state.store.transaction() as c:
        note = H.say(c, H.TICO_ACTOR, "bot:assistant", "A reminder", done["message"]["conversation_id"])
        c.execute(
            "INSERT INTO jobs(id,message_id,bot_id,created_at) VALUES(?,?,?,?)",
            (note["id"], note["id"], "assistant", H.now()),
        )
    assert listed(api, claim(api, r)) == (False, "bot", [])
