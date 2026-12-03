"""A person's Assistant can clear their inbox using the same read marks as the app."""

import pytest

from backend import updates
from backend.store import H
from backend.tests.helpers.api import as_member, get, put, restrict
from backend.tests.helpers.assistant import asked, assistant_turn
from backend.tests.helpers.mcp import call
from backend.tests.helpers.thread_api import new_thread, say


@pytest.fixture(params=[False, True], ids=["direct-api", "mcp"])
def mark_as_assistant(api, request):
    as_member(api, "ben@acme.example")
    put(api, "access/rules", {"assistant_direct": request.param})
    _, attempt = assistant_turn(api, "ben-test", "Mark the inbox items I've reviewed as read.")
    token = attempt["token"]

    def mark(path, body, tool, args, expected=200):
        if request.param:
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
