"""The Librarian (backend/librarian.py, docs/librarian.md): a person's question goes to a private docs
conversation with the built-in bot, a bot asks with a message flagged needs-action, and the Librarian acts as itself."""

import json
import pytest

from backend import librarian
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, post, ready, runner  # noqa: F401
from backend import bot_settings as BS

RESULTS = [
    {
        "type": "internal",
        "id": "d1",
        "path": "finance/refunds.md",
        "title": "Refund policy",
        "excerpt": "Refunds within 14 days",
        "score": 1.0,
    },
    {
        "type": "linked",
        "id": "l1",
        "title": "Help centre",
        "url": "https://help.example.com",
        "kind": "website",
        "description": "",
        "score": 0.5,
    },
]


@pytest.fixture
def desk(api, monkeypatch):
    """A company with an active Librarian on a computer, and the docs search stubbed (stream A's route)."""
    seen = []

    async def search(request, question):
        seen.append(question)
        return RESULTS

    monkeypatch.setattr(librarian, "_search", search)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO bots(id,slug,display_name,effort,state,created_at) "
            "VALUES('librarian','librarian','Librarian','','active',?)",
            (H.now(),),
        )
        c.execute("INSERT INTO bot_config(bot,team,owner_id) VALUES('librarian',NULL,'ana')")
        BS.write(c, 'librarian', {"runtime": "fake", "host": "keeper"})
    r = runner(api)
    assign(api, r, "librarian")
    ready(api, r, ["librarian"])
    api.seen, api.runner = seen, r
    return api


def words(api, task_id):
    """What the task was filed with: its first message and any instructions Tico gave its bot."""
    with api.app.state.store.read() as c:
        return H.task_words(c, task_id)


def ask(api, question, token="ana-test", expected=200, **more):
    return post(api, "docs/ask", {"question": question, **more}, token=token, expected=expected)


def test_a_question_goes_to_the_persons_private_docs_conversation_and_is_answered_there(desk):
    sent = ask(desk, "How long do refunds take?")
    assert sent["results"] == RESULTS and desk.seen == ["How long do refunds take?"]
    again = ask(desk, "And for gift cards?", conversation_id=sent["conversation_id"])
    assert again["conversation_id"] == sent["conversation_id"]  # one conversation, follow-ups too
    # The Librarian takes the question as itself: its token is the bot's, never the person's.
    attempt = claim(desk, desk.runner)
    assert get(desk, "me", attempt["token"])["actor"] == "bot:librarian"
    post(desk, f"attempts/{attempt['id']}/started", {"thread_id": "t"}, token=desk.runner["token"])
    post(
        desk,
        f"attempts/{attempt['id']}/complete",
        {
            "outcome": "completed",
            "text": r"14 days.\n\nRead Hub docs with your coworker. "
            "[Internal doc · Refund policy](doc:d1) `printf '\\n'`",
            "last_seq": 0,
        },
        token=desk.runner["token"],
    )
    snapshot = get(desk, f"conversations/{sent['conversation_id']}/snapshot")
    reply = next(m for m in snapshot["messages"] if m["sender_id"] == "bot:librarian")
    assert reply["in_reply_to"] in (sent["message_id"], again["message_id"])
    assert "Refund policy" in reply["body"]
    assert "14 days.\n\nRead Tico docs with your coworker." in reply["body"]
    assert "`printf '\\n'`" in reply["body"]


def test_a_long_question_gets_instant_results_and_reaches_the_librarian_in_full(desk):
    question = "What is our refund policy? " + "x" * 5000
    sent = ask(desk, question)
    assert sent["results"] == RESULTS
    assert desk.seen == [question[:4000]]
    with desk.app.state.store.read() as c:
        assert H.message(c, sent["message_id"])["body"] == question


def test_nobody_else_reads_or_posts_in_a_persons_docs_conversation_the_owner_included(desk):
    ana, ben = ask(desk, "What is our refund policy?"), ask(desk, "What is Ben's private question?", token="ben-test")
    assert ana["conversation_id"] != ben["conversation_id"]
    get(desk, f"conversations/{ben['conversation_id']}/messages", "ana-test", expected=404)  # the owner too
    get(desk, f"conversations/{ana['conversation_id']}/messages", "ben-test", expected=404)
    get(desk, f"conversations/{ana['conversation_id']}/snapshot", "cara-test", expected=404)
    ask(desk, "Sneaking in", token="ben-test", expected=404, conversation_id=ana["conversation_id"])
    post(
        desk,
        "messages",
        {"to": "librarian", "text": "Injected", "conversation_id": ana["conversation_id"]},
        token="ben-test",
        expected=404,
    )
    # A conversation that is not a docs conversation is not a place to ask.
    other = post(desk, "chat/ops", {"text": "hi"})["conversation_id"]
    ask(desk, "Wrong room", expected=422, conversation_id=other)


def test_docs_history_is_private_and_only_docs_rooms_can_be_reopened(desk):
    mine = ask(desk, "My private docs question")
    theirs = ask(desk, "Another private docs question", token="ben-test")
    ask(desk, "Another docs chat", token="ben-test", new_conversation=True)
    assert [row["id"] for row in get(desk, "librarian/conversations")["conversations"]] == [mine["conversation_id"]]
    other_history = get(desk, "librarian/conversations", token="ben-test")["conversations"]
    assert mine["conversation_id"] not in {row["id"] for row in other_history}
    post(desk, f"librarian/conversations/{theirs['conversation_id']}/reopen", {}, expected=404)
    post(desk, f"librarian/conversations/{mine['conversation_id']}/reopen", {}, token="ben-test", expected=404)
    post(desk, "librarian/conversations/missing/reopen", {}, expected=404)
    with desk.app.state.store.transaction() as c:
        other = H.open_conversation(
            c,
            "human:ana",
            ["human:ana", "bot:assistant"],
            kind="chat",
            scope="personal",
            owner_actor="human:ana",
            room_key="assistant",
        )
        direct = H.open_conversation(
            c, "human:ana", ["human:ana", "bot:librarian"], kind="chat", room_key="docs", owner_actor="human:ana"
        )
    for cid in (other["id"], direct["id"]):
        post(desk, f"librarian/conversations/{cid}/reopen", {}, expected=422)
    assert len(get(desk, "librarian/conversations")["conversations"]) == 1
    attempt = claim(desk, desk.runner)
    get(desk, "librarian/conversations", token=attempt["token"], expected=403)
    post(desk, f"librarian/conversations/{mine['conversation_id']}/reopen", {}, token=attempt["token"], expected=403)


def test_a_bot_asks_the_librarian_with_a_needs_action_message_and_the_final_text_is_the_reply(desk):
    ops = runner(desk, label="Ops Mac")
    assign(desk, ops, "ops")
    ready(desk, ops, ["ops"])
    post(desk, "chat/ops", {"text": "Please look at the refund docs"})
    turn = claim(desk, ops)
    question = post(
        desk,
        "messages",
        {"to": "librarian", "text": "How long do refunds take?", "needs_action": True, "wait_s": 60},
        token=turn["token"],
    )
    attempt = claim(desk, desk.runner)
    assert attempt["bot"] == "librarian"
    post(desk, f"attempts/{attempt['id']}/started", {"thread_id": "t"}, token=desk.runner["token"])
    post(
        desk,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "text": "Not in the docs.", "last_seq": 0},
        token=desk.runner["token"],
    )
    with desk.app.state.store.read() as c:
        reply = c.execute(
            "SELECT body FROM messages WHERE sender_id='bot:librarian' AND in_reply_to=?", (question["id"],)
        ).fetchone()
        assert reply["body"] == "Not in the docs."
    ask(desk, "A bot uses hub docs ask, not this route", token=turn["token"], expected=403)


def test_mcp_docs_ask_status_collects_the_same_private_answer(desk):
    from backend.mcp import InProcessApi
    from backend.tests.helpers.mcp import call

    assert InProcessApi.docs_wait_max == 20
    err, pending = call(desk, "tico_doc_ask", {"question": "Refund window?", "wait_s": 0})
    assert not err and pending["timeout"] and pending["message_id"] and pending["conversation_id"]
    ids = {k: pending[k] for k in ("message_id", "conversation_id")}
    err, waiting = call(desk, "tico_doc_ask_status", ids)
    assert not err and waiting == pending
    err, refused = call(desk, "tico_doc_ask_status", ids, token="ben-test")
    assert err and refused["error"] == "not_found"
    attempt = claim(desk, desk.runner)
    post(desk, f"attempts/{attempt['id']}/started", {"thread_id": "t"}, token=desk.runner["token"])
    post(
        desk,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "text": "14 days. [Internal doc · Refund policy](doc:d1)", "last_seq": 0},
        token=desk.runner["token"],
    )
    err, final = call(desk, "tico_doc_ask_status", ids)
    assert not err and final["covered"] and final["answer"].startswith("14 days")
    snapshot = get(desk, f"conversations/{pending['conversation_id']}/snapshot")
    assert len([m for m in snapshot["messages"] if m["sender_id"] == "human:ana"]) == 1


def test_a_research_request_is_one_task_to_the_librarian_for_that_page_and_section(desk):
    doc = post(
        desk,
        "docs",
        {"title": "Competitors", "body": "# Competitors\n\n## Pricing\n\nTBD.", "path": "sales/competitors.md"},
    )["doc"]
    asked = post(
        desk,
        "librarian/research",
        {"target": doc["id"], "section": "Pricing", "instructions": "Add Acme's and Northwind's public list prices."},
    )
    assert asked["kind"] == "doc" and asked["target"] == doc["id"]
    task = get(desk, f"tasks/{asked['task_id']}")
    task = task.get("task", task)
    assert task["owner_id"] == "bot:librarian" and task["title"] == "Research: Competitors · Pricing"
    said = words(desk, task["id"])
    assert "Add Acme's and Northwind's public list prices." in said
    assert "Target: " + doc["id"] in said and "playbooks/research-a-section.md" in said
    again = post(
        desk,
        "librarian/research",
        {"target": "sales/competitors.md", "section": "Pricing", "instructions": "And Initech."},
    )
    assert again["task_id"] != asked["task_id"]  # asking again is a second task
    assert "research" in str(task["labels"])  # the playbook checks it
    # Nothing to add to, a bot asking, and a locked doc are refused before anything is filed.
    post(desk, "librarian/research", {"target": "market/overview", "instructions": "x"}, expected=404)
    post(desk, "librarian/research", {"target": "nope", "instructions": "x"}, expected=404)
    post(
        desk,
        "librarian/research",
        {"target": doc["id"], "instructions": "x"},
        token=desk.runner["token"],
        expected=403,
    )
    with desk.app.state.store.transaction() as c:
        c.execute("UPDATE docs SET locked=1 WHERE id=?", (doc["id"],))
    post(desk, "librarian/research", {"target": doc["id"], "instructions": "x"}, expected=409)


def test_docs_first_visit_takes_the_sources_and_files_one_setup_task(desk):
    # A first visit asks while Docs holds nothing a person wrote or linked; the Librarian's own map does not count.
    post(desk, "docs", {"title": "Docs index", "body": "x", "path": "_librarian/index.md"})
    assert get(desk, "librarian/setup")["docs"]["show"] is True
    # Skipping is each person's own: Ben's skip leaves it showing for Ana.
    assert post(desk, "librarian/setup/docs", {"skip": True}, token="ben-test")["docs"]["show"] is False
    assert get(desk, "librarian/setup")["docs"]["show"] is True
    post(desk, "librarian/setup/docs", {}, expected=422)  # nothing to set up from
    post(desk, "librarian/setup/docs", {"sources": ["not a link"]}, expected=422)
    assert get(desk, "doc-sources")["sources"] == []  # a refusal adds nothing
    done = post(
        desk,
        "librarian/setup/docs",
        {
            "sources": ["https://github.com/acme/handbook", "https://help.acme.example", "https://help.acme.example"],
            "note": "Policies are in Google Drive.",
        },
    )
    assert [s["kind"] for s in done["sources"]] == ["github", "website"]
    assert {s["url"] for s in get(desk, "doc-sources")["sources"]} == {
        "https://github.com/acme/handbook",
        "https://help.acme.example",
    }
    task = get(desk, f"tasks/{done['task_id']}")
    task = task.get("task", task)
    assert task["owner_id"] == "bot:librarian" and task["title"] == "Set up Docs"
    said = words(desk, task["id"])
    assert "https://help.acme.example" in said and "Policies are in Google Drive." in said
    assert "playbooks/docs-setup.md" in said
    # Docs is past its first visit for everyone now, and Ben can still set up more from the menu.
    after = get(desk, "librarian/setup")["docs"]
    assert after["show"] is False and after["task"]["id"] == done["task_id"]
    assert post(desk, "librarian/setup/docs", {"sources": ["https://help.acme.example"]}, token="ben-test")["task_id"]
    # Bots and a Librarian that is off are refused: the Librarian's own turn credential, not a runner's.
    ask(desk, "Where do refunds live?")
    bot = claim(desk, desk.runner)["token"]
    get(desk, "librarian/setup", token=bot, expected=403)
    post(desk, "librarian/setup/docs", {"note": "x"}, token=bot, expected=403)
    with desk.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='paused' WHERE slug='librarian'")
    post(desk, "librarian/setup/docs", {"note": "x"}, expected=409)
