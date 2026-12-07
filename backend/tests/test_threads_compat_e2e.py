"""The `/api/v2/conversations/*` aliases clients still call (docs/dev/threads-contract.md, section 10): a person posts
in a chat with a bot and reads it back, and a chat another person may not read answers as missing and leaks no text.
"""

from backend.tests.helpers.api import headers, post, setup_attempt  # noqa: F401  (the api fixture)
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)


def read(api, cid, token="ana-test", **query):
    r = api.get(f"/api/v2/conversations/{cid}/messages", params=query, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()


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
