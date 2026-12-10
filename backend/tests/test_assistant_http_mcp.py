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
    assert {
        "tico_assistant_propose",
        "tico_task_create",
        "tico_task_update",
        "tico_task_snooze",
        "tico_task_unsnooze",
        "tico_task_attach",
        "tico_task_label",
        "tico_task_link",
        "tico_task_child_create",
        "tico_sql",
        "tico_doc_write",
        "tico_slack_readable_channels",
        "tico_thread_show",
        "tico_thread_search",
        "tico_calendar_list",
        "tico_calendar_schedule",
        "tico_calendar_status",
        "tico_calendar_events",
        "tico_calendar_free",
        "tico_calendar_add",
        "tico_calendar_move",
        "tico_calendar_cancel",
        "tico_calendar_search",
    } <= tools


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


def test_assistant_sql_reads_with_the_persons_rights_even_when_direct_actions_are_off(api):
    put(api, "access/rules", {"delegated_bots_direct": False})
    with api.app.state.store.transaction() as c:
        own = H.task_create(c, "human:ben", "Ben's private task", "", "human:ben", private=True)["id"]
        other = H.task_create(c, "human:cara", "Cara's private task", "", "human:cara", private=True)["id"]
    _, attempt = assistant_turn(api, "ben-test", "Look up my private task.")
    token = attempt["token"]

    body = {"sql": "SELECT id FROM tasks WHERE id IN (:own, :other)", "params": {"own": own, "other": other}}
    answer = api.post("/api/v2/sql", json=body, headers=headers(token))
    assert answer.status_code == 200 and answer.json()["rows"] == [[own]], answer.text
    err, result = call(api, "tico_sql", body, token=token)
    assert not err and result["rows"] == [[own]], result

    refused = api.post("/api/v2/sql", json={"sql": "UPDATE tasks SET title = 'Changed'"}, headers=headers(token))
    assert refused.status_code == 422, refused.text
    assert get(api, f"tasks/{own}", "ben-test")["task"]["title"] == "Ben's private task"


def test_assistant_reads_and_searches_linked_slack_threads_with_the_persons_access(api):
    from backend import threads

    with api.app.state.store.transaction() as c:
        now = H.now()
        channels = {}
        for name, audience in (("#sales", "company"), ("#private-sales", "members")):
            thread = threads.create(c, "human:ana", title=name, audience=audience)["id"]
            channels[name] = thread
            c.execute(
                "INSERT INTO slack_thread_links(id,thread_id,channel_ref,channel_name,state,linked_by,"
                "created_at,updated_at) VALUES (?,?,?,?,'active','human:ana',?,?)",
                (H.new_id(), thread, name, name.lstrip("#"), now, now),
            )
            threads.post(c, "human:ana", thread, f"Forecast for {name}")

    _, attempt = assistant_turn(api, "ben-test", "Who posted the update in #sales?")
    token = attempt["token"]
    err, result = call(api, "tico_slack_readable_channels", {}, token=token)
    sales = channels["#sales"]
    assert not err and {source["id"] for source in result["channels"]} == {f"slack:{sales}"}, result
    err, result = call(api, "tico_thread_show", {"thread": sales}, token=token)
    assert not err, result
    [message] = result["messages"]
    assert (message["body"], message["sender_id"]) == ("Forecast for #sales", "human:ana")
    err, result = call(api, "tico_thread_search", {"q": "Forecast"}, token=token)
    assert not err, result
    assert [hit["thread_id"] for hit in result["hits"]] == [sales], result
