"""The `/api/v2/conversations/*` aliases clients still call (docs/dev/threads-contract.md, section 10): a person posts
in a chat with a bot and reads it back, the list is the caller's own and only the owner filters it by bot, and a chat
another person may not read answers as missing and leaks no text."""

from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend.tests.helpers.api import headers, post, setup_attempt  # noqa: F401  (the api fixture)


def read(api, cid, token="ana-test", **query):
    r = api.get(f"/api/v2/conversations/{cid}/messages", params=query, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()


def test_the_conversation_list_is_the_callers_own_and_only_the_owner_filters_by_bot(api):
    mine = post(api, "chat/ops", {"text": "Ana's question"})
    theirs = post(api, "chat/ops", {"text": "Ben's question"}, "ben-test")
    listed = api.get("/api/v2/conversations", headers=headers())
    assert listed.status_code == 200 and listed.json()["actor"] == "human:ana"
    rows = listed.json()["conversations"]
    assert mine["conversation_id"] in {r["id"] for r in rows}
    assert theirs["conversation_id"] not in {r["id"] for r in rows}
    # The fields the chat list reads: which room it is, its kind, and whether it belongs to a task.
    assert {"id", "kind", "task_id", "participants"} <= set(rows[0])
    ids = lambda r: {c["id"] for c in r.json()["conversations"]}
    assert mine["conversation_id"] in ids(
        api.get("/api/v2/conversations", params={"chat_with": "ops"}, headers=headers())
    )
    owner_view = api.get("/api/v2/conversations", params={"bot": "ops"}, headers=headers())
    assert owner_view.status_code == 200 and mine["conversation_id"] in ids(owner_view)
    assert theirs["conversation_id"] not in ids(owner_view), "a personal chat is its person's, owner or not"
    refused = api.get("/api/v2/conversations", params={"bot": "ops"}, headers=headers("ben-test"))
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "forbidden"


def test_a_person_opens_a_chat_with_a_bot_posts_in_it_and_reads_the_post_back(api):
    created = post(api, "conversations", {"participants": ["bot:ops"], "kind": "chat"})
    assert created["id"] and created["kind"] == "chat" and "bot:ops" in created["participants"]
    chat = post(api, "chat/ops", {"text": "Hello"})
    assert chat["conversation_id"] == created["id"], "opening the chat again is the bot page's own chat"
    cid = created["id"]
    sent = post(api, f"conversations/{cid}/messages", {"text": "Second line"})["message"]
    assert sent["conversation_id"] == cid and sent["body"] == "Second line"
    page = read(api, cid)
    assert [m["id"] for m in page["messages"]][-2:] == [chat["id"], sent["id"]]
    assert page["messages"][-1]["body"] == "Second line"


def test_a_chat_another_person_may_not_read_looks_missing_and_leaks_no_text(api):
    secret = "Ana's private plan for the Acme renewal"
    cid = post(api, "chat/ops", {"text": secret})["conversation_id"]
    # A hidden chat looks missing (Auth.conversation answers 404 not_found, docs/dev/threads-contract.md): the same answer
    # as a chat that does not exist, so no reader can tell them apart.
    nowhere = "00000000-0000-4000-8000-000000000000"
    reads = [
        ("GET", f"conversations/{cid}/messages"),
        ("GET", f"conversations/{cid}/snapshot"),
        ("GET", f"conversations/{cid}/outline"),
    ]
    for method, path in reads:
        r = api.request(method, "/api/v2/" + path, headers=headers("ben-test"))
        missing = api.request(method, "/api/v2/" + path.replace(cid, nowhere), headers=headers("ben-test"))
        assert r.status_code == 404 and r.json()["error"]["code"] == "not_found", (path, r.text[:200])
        assert r.status_code == missing.status_code and r.json()["error"] == missing.json()["error"], path
        assert secret not in r.text, path
    r = api.post(f"/api/v2/conversations/{cid}/messages", json={"text": "Injected"}, headers=headers("ben-test"))
    missing = api.post(
        f"/api/v2/conversations/{nowhere}/messages", json={"text": "Injected"}, headers=headers("ben-test")
    )
    assert r.status_code == 404 and r.json()["error"] == missing.json()["error"] and secret not in r.text
    listed = api.get("/api/v2/conversations", headers=headers("ben-test")).json()["conversations"]
    assert cid not in {c["id"] for c in listed}
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM messages WHERE body='Injected'").fetchone()[0] == 0
