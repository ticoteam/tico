"""A person's Assistant reaches the hub's HTTP MCP server (POST /api/v2/mcp) whatever the switch "Assistant acts without
asking" says: the switch is applied to each tool call inside, as on the direct API, never to the envelope."""

import pytest

from backend import changelog
from backend.tests.helpers.api import get, headers, put
from backend.store import H
from backend.tests.helpers.assistant import assistant_turn, turn_message
from backend.tests.helpers.mcp import call, rpc


def shipped(api, monkeypatch, tmp_path):
    """One packaged product entry, unread by everyone: the person's own read mark to set."""
    monkeypatch.setattr(api.app.state.store.settings, "registry_dir", tmp_path)
    (tmp_path / "product-updates.yaml").write_text("- title: Search tasks\n  bullets: [Find any task]\n")
    return changelog.packaged_products(api.app.state.store.settings)[0]["id"]


@pytest.fixture(
    params=[(False, False), (False, True), (True, False), (True, True)],
    ids=["direct-off-api", "direct-off-mcp", "direct-on-api", "direct-on-mcp"],
)
def turn(api, request):
    """The person's Assistant turn under one cell of the matrix: the switch on or off, by the direct API or HTTP MCP.
    `write(path, body, tool, args)` makes one write through that transport and answers (refused?, result)."""
    direct, over_mcp = request.param
    put(api, "access/rules", {"delegated_bots_direct": direct})
    _, attempt = assistant_turn(api, "ben-test", "Mark what's new read, then create a task to review the budget.")
    token = attempt["token"]

    def write(path, body, tool, args):
        if over_mcp:
            err, result = call(api, tool, args, token=token)
            return err, result["error"] if err else result
        r = api.post("/api/v2/" + path, json=body, headers={**headers(token), "X-Tico-On-Behalf-Of": "turn"})
        if r.status_code != 200:
            return True, r.json()["error"]["code"]
        return False, r.json()

    return direct, over_mcp, token, write


def test_the_persons_read_marks_run_on_every_transport_and_switch(api, turn, monkeypatch, tmp_path):
    _, _, _, write = turn
    entry = shipped(api, monkeypatch, tmp_path)
    body = {"ids": [entry]}
    err, result = write("changelog/read", body, "tico_changelog_mark_read", body)
    assert not err, result
    assert entry not in [e["id"] for e in get(api, "changelog?unread=true", "ben-test")["entries"]]
    assert entry in [e["id"] for e in get(api, "changelog?unread=true", "cara-test")["entries"]]


@pytest.mark.parametrize("direct", [False, True], ids=["direct-off", "direct-on"])
def test_the_tool_listing_answers_on_every_switch(api, direct):
    put(api, "access/rules", {"delegated_bots_direct": direct})
    _, attempt = assistant_turn(api, "ben-test", "What can you do for me?")
    token = attempt["token"]
    tools = {tool["name"] for tool in rpc(api, "tools/list", token=token)["result"]["tools"]}
    assert {"tico_assistant_propose", "tico_task_create"} <= tools


def test_a_write_the_switch_holds_back_is_refused_on_both_transports(api, turn):
    direct, _, _, write = turn
    before = get(api, "tasks?owner=ben", "ben-test")
    body = {"title": "Review the budget", "owner": "ben"}
    err, result = write("tasks", body, "tico_task_create", body)
    if direct:
        assert not err, result
    else:
        assert (err, result) == (True, "confirm_required")
        assert get(api, "tasks?owner=ben", "ben-test") == before


def test_the_envelope_still_needs_an_unedited_cited_turn_with_direct_actions_off(api, monkeypatch, tmp_path):
    put(api, "access/rules", {"delegated_bots_direct": False})
    _, attempt = assistant_turn(api, "ben-test", "Mark what's new read.")
    entry = shipped(api, monkeypatch, tmp_path)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET edited_at=? WHERE id=?", (H.now(), turn_message(api, attempt)))

    r = api.post(
        "/api/v2/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "tico_changelog_mark_read", "arguments": {"ids": [entry]}},
        },
        headers=headers(attempt["token"]),
    )
    assert r.status_code == 403 and r.json()["error"]["code"] == "confirm_required", r.text
    assert entry in [e["id"] for e in get(api, "changelog?unread=true", "ben-test")["entries"]]
