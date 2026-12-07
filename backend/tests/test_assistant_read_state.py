"""A person's Assistant can clear their inbox using the same read marks as the app."""

import json

import pytest

from backend import updates
from backend.store import H
from backend.tests.helpers.api import as_member, get, post, put, restrict
from backend.tests.helpers.assistant import asked, assistant_turn, turn_message
from backend.tests.helpers.mcp import call, rpc
from backend.tests.helpers.thread_api import new_thread, say
from clients import hubtools


@pytest.fixture(
    params=[(False, False), (False, True), (True, False), (True, True)],
    ids=["direct-off-api", "direct-off-mcp", "direct-on-api", "direct-on-mcp"],
)
def mark_as_assistant(api, request):
    as_member(api, "ben@acme.example")
    direct, over_mcp = request.param
    put(api, "access/rules", {"delegated_bots_direct": direct})
    _, attempt = assistant_turn(api, "ben-test", "Mark the inbox items I've reviewed as read.")
    token = attempt["token"]

    def mark(path, body, tool, args, expected=200):
        if over_mcp:
            err, result = call(api, tool, args, token=token)
            assert err == (expected != 200), result
            if err:
                assert result["error"] == {403: "forbidden", 404: "not_found"}[expected], result
            return result
        return asked(api, path, body, token, "turn", expected=expected)

    return mark


def test_update_marks_use_the_persons_visibility_and_read_state(api, mark_as_assistant):
    with api.app.state.store.transaction() as c:
        restrict(c, "finance", people=["ana"])
        shared = updates.post(c, "human:ana", "- Team update")["id"]
        private = updates.post(c, "finance", "- Restricted update")["id"]

    batch = {"ids": [shared, private]}
    mark_as_assistant("updates/read", batch, "tico_update_mark_read", batch, expected=404)
    assert not get(api, f"updates/{shared}", "ben-test")["update"]["read"]
    body = {"ids": [shared]}
    assert mark_as_assistant("updates/read", body, "tico_update_mark_read", body) == {"marked": 1, "read": True}
    assert get(api, f"updates/{shared}", "ben-test")["update"]["read"]
    assert not get(api, f"updates/{shared}", "cara-test")["update"]["read"]
    assert not get(api, f"updates/{private}", "ana-test")["update"]["read"]


def test_changelog_marks_only_the_persons_selected_entries(api, mark_as_assistant, monkeypatch, tmp_path):
    monkeypatch.setattr(api.app.state.store.settings, "registry_dir", tmp_path)
    (tmp_path / "product-updates.yaml").write_text(
        "- title: Search tasks\n  bullets: [Search across the team.]\n"
        "- title: Browse the team\n  bullets: [Open the team chart.]\n"
    )
    path = "changelog?kind=product&unread=true"
    first, second = [entry["id"] for entry in get(api, path, "ben-test")["entries"]]
    body = {"ids": [first]}
    assert mark_as_assistant("changelog/read", body, "tico_changelog_mark_read", body)["unread_count"] == 1
    assert [entry["id"] for entry in get(api, path, "ben-test")["entries"]] == [second]
    assert [entry["id"] for entry in get(api, path, "ana-test")["entries"]] == [first, second]


def test_message_acknowledgment_requires_a_delivery_for_the_person(api, mark_as_assistant):
    with api.app.state.store.transaction() as c:
        mine = H.notice(c, "bot:ops", "human:ben", "Ben's inbox item")["id"]
        theirs = H.notice(c, "bot:ops", "human:cara", "Cara's inbox item")["id"]

    mark_as_assistant(f"messages/{theirs}/ack", {}, "tico_message_mark_read", {"message_id": theirs}, expected=403)
    assert mark_as_assistant(f"messages/{mine}/ack", {}, "tico_message_mark_read", {"message_id": mine}) == {
        "read": True
    }
    with api.app.state.store.read() as c:
        assert H.message(c, mine)["read_at"] is not None
        assert H.message(c, theirs)["read_at"] is None


def test_thread_marks_follow_the_persons_membership_and_read_state(api, mark_as_assistant):
    shared = new_thread(api, members=("human:ben", "human:cara"))["id"]
    root_post = say(api, shared, "One for both readers.")
    branch = new_thread(api, members=(), parent_message_id=root_post["id"])["id"]
    say(api, branch, "A follow-up for both readers.")
    private = new_thread(api, members=("human:cara",), body="Cara's thread.")["id"]

    mark_as_assistant(
        f"threads/{private}/read", {"seq": 1}, "tico_thread_read", {"thread": private, "seq": 1}, expected=404
    )
    mark_as_assistant(
        f"threads/{private}/read-all", {}, "tico_thread_read", {"thread": private, "all": True}, expected=404
    )
    seq = root_post["seq"]
    result = mark_as_assistant(
        f"threads/{shared}/read", {"seq": seq}, "tico_thread_read", {"thread": shared, "seq": seq}
    )
    assert result["last_read_seq"] == seq
    assert get(api, f"threads/{branch}", "ben-test")["me"]["unread"] == 1

    result = mark_as_assistant(f"threads/{shared}/read-all", {}, "tico_thread_read", {"thread": shared, "all": True})
    assert result == {"threads": 2}
    for thread in (shared, branch):
        assert get(api, f"threads/{thread}", "ben-test")["me"]["unread"] == 0
        assert get(api, f"threads/{thread}", "cara-test")["me"]["unread"] == 1
    assert get(api, f"threads/{private}", "cara-test")["me"]["unread"] == 1


@pytest.mark.parametrize("direct", [False, True], ids=["direct-off", "direct-on"])
def test_read_tools_are_discoverable_from_the_persons_turn(api, direct):
    put(api, "access/rules", {"delegated_bots_direct": direct})
    _, attempt = assistant_turn(api, "ben-test", "Mark my inbox items read.")
    token = attempt["token"]
    listing = rpc(api, "tools/list", token=token)["result"]["tools"]
    assert {
        "tico_changelog_mark_read",
        "tico_message_mark_read",
        "tico_thread_read",
        "tico_update_mark_read",
    } <= {tool["name"] for tool in listing}
    assert len(json.dumps(listing).encode("utf-8")) <= 100_000

    # Loading the person's Assistant chat and acknowledging their inbox are separate operations.
    refused = get(api, "assistant", token, expected=403)
    assert (
        refused["error"]["detail"]
        == "Only the person can do this, not the " + api.app.state.store.settings.assistant_name
    )
    with api.app.state.store.transaction() as c:
        message = H.notice(c, "bot:ops", "human:ben", "Read this inbox item.")["id"]
    err, result = call(api, "tico_message_mark_read", {"message_id": message}, token=token)
    assert not err and result == {"read": True}


def test_message_and_thread_read_marks_require_an_unedited_turn(api):
    put(api, "access/rules", {"delegated_bots_direct": False})
    _, attempt = assistant_turn(api, "ben-test", "Mark my inbox items read.")
    token = attempt["token"]
    cited = turn_message(api, attempt)
    thread = new_thread(api)["id"]
    seq = say(api, thread, "An unread thread post.")["seq"]
    with api.app.state.store.transaction() as c:
        acked = H.notice(c, "bot:ops", "human:ben", "Already reviewed.")["id"]
        unread = H.notice(c, "bot:ops", "human:ben", "Leave this unread.")["id"]

    asked(api, f"messages/{acked}/ack", {}, token, "turn")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET edited_at=? WHERE id=?", (H.now(), cited))

    for path, body in (
        (f"messages/{unread}/ack", {}),
        (f"threads/{thread}/read", {"seq": seq}),
        (f"threads/{thread}/read-all", {}),
    ):
        error = asked(api, path, body, token, "turn", expected=403)["error"]
        assert error["code"] == "on_behalf_of" and "edited" in error["detail"]

    assert get(api, f"threads/{thread}", "ben-test")["me"]["unread"] == 1
    with api.app.state.store.read() as c:
        assert H.message(c, unread)["read_at"] is None
        detail = c.execute("SELECT detail FROM events WHERE target=? AND action='message.read'", (acked,)).fetchone()[0]
        assert json.loads(detail)["delegation"]["cited"] == cited


def test_assistant_thread_read_audit_records_the_citation_for_both_modes(api):
    _, attempt = assistant_turn(api, "ben-test", "Mark my threads read.")
    token = attempt["token"]
    cited = turn_message(api, attempt)
    single = post(
        api, "threads", {"title": "Private conversation", "audience": "members", "members": ["human:cara"]}, "ben-test"
    )["id"]
    say(api, single, "Read this post.", token="cara-test")
    get(api, f"threads/{single}", "ana-test", expected=404)
    root = new_thread(api)["id"]
    root_post = say(api, root, "Read this thread.")
    child = new_thread(api, members=(), parent_message_id=root_post["id"])["id"]
    say(api, child, "Read this reply too.")

    single_mark = asked(api, f"threads/{single}/read", {"seq": 1}, token, "turn")
    subtree_mark = asked(api, f"threads/{root}/read-all", {}, token, "turn")

    for thread, mode, result in ((single, "read", single_mark), (root, "read-all", subtree_mark)):
        path = f"audit?object=thread:{thread}"
        [entry] = [row for row in get(api, path, "ben-test")["rows"] if row["via"] == "assistant"]
        assert entry["actor"] == "human:ben"
        assert entry["via"] == "assistant"
        assert entry["after"]["action"] == mode
        assert entry["after"]["result"] == result
        assert entry["after"]["delegation"]["cited"] == cited
        assert all(row["via"] != "assistant" for row in get(api, path, "ana-test")["rows"])


def test_assistant_read_rechecks_the_instruction_in_the_write_transaction(api, monkeypatch):
    _, attempt = assistant_turn(api, "ben-test", "Mark my inbox items read.")
    cited = turn_message(api, attempt)
    thread = new_thread(api, body="Leave this unread if the instruction changes.")["id"]
    path = f"threads/{thread}/read"
    store = api.app.state.store
    mutate = store.mutate

    def mutate_after_edit(identity, operation, *args, **kwargs):
        if operation == f"/api/v2/{path}":
            with store.transaction() as c:
                c.execute("UPDATE messages SET edited_at=? WHERE id=?", (H.now(), cited))
        return mutate(identity, operation, *args, **kwargs)

    monkeypatch.setattr(store, "mutate", mutate_after_edit)
    refused = asked(api, path, {"seq": 1}, attempt["token"], "turn", expected=403)
    assert refused["error"]["code"] == "on_behalf_of"
    assert get(api, f"threads/{thread}", "ben-test")["me"]["unread"] == 1


@pytest.mark.parametrize("mode", ["message", "thread", "subtree"])
def test_http_mcp_dispatch_rechecks_the_instruction_after_the_envelope(api, monkeypatch, mode):
    put(api, "access/rules", {"delegated_bots_direct": False})
    _, attempt = assistant_turn(api, "ben-test", "Mark my inbox items read.")
    cited = turn_message(api, attempt)
    thread = new_thread(api, body="Leave this thread unread.")["id"]
    with api.app.state.store.transaction() as c:
        message = H.notice(c, "bot:ops", "human:ben", "Leave this message unread.")["id"]

    handle = hubtools.Protocol.handle

    def handle_after_edit(protocol, request):
        assert H.DELEGATION.get()["cited"] == cited
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE messages SET edited_at=? WHERE id=?", (H.now(), cited))
        return handle(protocol, request)

    monkeypatch.setattr(hubtools.Protocol, "handle", handle_after_edit)
    tool, args = {
        "message": ("tico_message_mark_read", {"message_id": message}),
        "thread": ("tico_thread_read", {"thread": thread, "seq": 1}),
        "subtree": ("tico_thread_read", {"thread": thread, "all": True}),
    }[mode]
    err, result = call(api, tool, args, token=attempt["token"])
    assert err and result["error"] == "confirm_required", result
    assert get(api, f"threads/{thread}", "ben-test")["me"]["unread"] == 1
    with api.app.state.store.read() as c:
        assert H.message(c, message)["read_at"] is None
