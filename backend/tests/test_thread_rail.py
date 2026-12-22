"""Pins, the rail, Browse and Catch up (docs/dev/threads-contract.md §10.1) over real SQLite: a pin needs read and only
a manager pins for everyone; a reader unpins a pin for everyone for themselves alone; the rail holds the threads one is
in and never a 1:1 DM or a Home; a hidden thread never shows in any of them; Catch up puts mentions first, shows new
messages in tree order and pages; every list keeps to its byte budget; a group chat needs a name, for people and bots. The batched per-message checks
keep to what the reader may read, and the rail's slow statements, rewritten to start from the rows they can return,
answer as the SQL they replace did (the old SQL stays here as the oracle). Fictional people only: ana (owner), ben (bot admin) and cara."""

import importlib
import itertools
import json
import re
import sqlite3

import pytest

from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend.tests.helpers.api import get, headers  # noqa: F401  (the fixture and its helpers)
from backend.tests.helpers.thread_events import cursor, read_as, who
from backend import read_cache, thread_rail, threads
from backend.tests.helpers.files import turn
from backend.tests.helpers.pages import page as new_page
from backend.tests.helpers.thread_rail_batches import (
    EARLIER,
    bot_reply,
    home as bot_home,
    seed_finished_task_replies,
    seed_replies,
)
from backend.config import Settings
from backend.store import H, Problem, Store


def new_thread(api, title="Budget", members=("human:ben",), audience="members", token="ana-test", **extra):
    payload = {"title": title, "audience": audience, **extra}
    if audience == "members":
        payload["members"] = list(members)
    response = api.post("/api/v2/threads", json=payload, headers=headers(token))
    assert response.status_code == 200, response.text
    return response.json()


def say(api, thread_id, text, token="ana-test", **extra):
    response = api.post(f"/api/v2/threads/{thread_id}/messages", json={"text": text, **extra}, headers=headers(token))
    assert response.status_code == 200, response.text
    return response.json()


def post_as(api, thread_id, actor, text, **kw):
    with api.app.state.store.transaction() as c:
        return threads.post(c, actor, thread_id, text, **kw)


def pin(api, thread_id, token, method="put"):
    return getattr(api, method)(f"/api/v2/threads/{thread_id}/pin", headers=headers(token))


def everyone(api, thread_id, value, token="ana-test"):
    return api.patch(f"/api/v2/threads/{thread_id}", json={"pinned_for_everyone": value}, headers=headers(token))


def listed(api, path, token, **params):
    response = api.get(f"/api/v2/threads/{path}", params=params, headers=headers(token))
    assert response.status_code == 200, response.text
    return response.json()


def ids(rows):
    return [r["id"] for r in rows]


def read_up(api, thread_id, token):
    last = api.get(f"/api/v2/threads/{thread_id}", headers=headers(token)).json()["last_seq"]
    assert api.post(f"/api/v2/threads/{thread_id}/read", json={"seq": last}, headers=headers(token)).status_code == 200


def group_dm(api, members, title, token="ana-test"):
    response = api.post("/api/v2/threads/dm", json={"members": list(members), "title": title}, headers=headers(token))
    assert response.status_code == 200, response.text
    return response.json()


def test_a_pin_needs_read_is_the_readers_own_and_a_sub_thread_is_refused(api):
    thread = new_thread(api)
    refused = pin(api, thread["id"], "cara-test")
    assert refused.status_code == 404 and thread["id"] not in refused.text
    got = pin(api, thread["id"], "ben-test")
    assert got.status_code == 200, got.text
    assert got.json()["me"]["pinned"] is True and got.json()["pinned_for_everyone"] is False
    assert api.get(f"/api/v2/threads/{thread['id']}", headers=headers("ana-test")).json()["me"]["pinned"] is False
    topic = say(api, thread["id"], "First topic")
    sub = new_thread(api, title="Sub", members=(), parent_message_id=topic["id"])
    assert pin(api, sub["id"], "ben-test").status_code == 422
    assert pin(api, thread["id"], "ben-test", "delete").json()["me"]["pinned"] is False
    with api.app.state.store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM thread_pins WHERE thread_id=?", (thread["id"],)).fetchone()[0] == 0
        audits = c.execute("SELECT COUNT(*) FROM audit_log WHERE object=?", ("thread:" + thread["id"],)).fetchone()[0]
    assert audits >= 2


def test_only_a_manager_pins_for_everyone_and_never_a_one_to_one_dm_a_home_a_task_or_a_meeting(api):
    thread = new_thread(api, members=("human:ben", "human:cara"))
    assert everyone(api, thread["id"], True, "cara-test").status_code == 403
    got = everyone(api, thread["id"], True)
    assert got.status_code == 200, got.text
    assert got.json()["pinned_for_everyone"] is True
    assert api.get(f"/api/v2/threads/{thread['id']}", headers=headers("cara-test")).json()["me"]["pinned"] is True
    dm = api.get("/api/v2/threads/dm", params={"with": "human:ben"}, headers=headers("ana-test")).json()
    home = api.get("/api/v2/threads/home/human:ana", headers=headers("ana-test")).json()
    for refused in (dm, home):
        answer = everyone(api, refused["id"], True)
        assert answer.status_code == 422 and answer.json()["error"]["code"] == "pin_everyone"
    assert everyone(api, group_dm(api, ["human:ben", "human:cara"], "Ops")["id"], True).status_code == 200
    for audience in ("task", "meeting"):
        other = new_thread(api, title=audience)
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE conversations SET audience=? WHERE id=?", (audience, other["id"]))
            with pytest.raises(Problem) as caught:
                thread_rail.set_pinned_for_everyone(c, "human:ana", other["id"], True)
        assert caught.value.status == 422 and caught.value.code == "pin_everyone"


def test_a_pin_for_everyone_reaches_every_reader_and_one_reader_unpins_it_for_themselves(api):
    hall = new_thread(api, title="All hands", audience="company")
    assert everyone(api, hall["id"], True).status_code == 200
    for token in ("ben-test", "cara-test"):  # neither ever joined it
        assert hall["id"] in ids(listed(api, "rail", token)["pinned"])
    assert pin(api, hall["id"], "cara-test", "delete").json()["me"]["pinned"] is False
    assert hall["id"] not in ids(
        listed(api, "rail", "cara-test")["pinned"] + listed(api, "rail", "cara-test")["threads"]
    )
    assert hall["id"] in ids(listed(api, "rail", "ben-test")["pinned"])
    # Taking the pin off drops the unpin; pinning it again reaches cara too.
    assert everyone(api, hall["id"], False).json()["pinned_for_everyone"] is False
    assert everyone(api, hall["id"], True).status_code == 200
    assert hall["id"] in ids(listed(api, "rail", "cara-test")["pinned"])


def test_the_rail_is_the_threads_one_is_in_by_title_and_never_a_one_to_one_dm_or_a_home(api):
    beta = new_thread(api, title="Beta")
    alpha = new_thread(api, title="alpha")
    gamma = group_dm(api, ["human:ben", "human:cara"], "Gamma")
    zeta = new_thread(api, title="Zeta", audience="company")
    dm = api.get("/api/v2/threads/dm", params={"with": "human:ben"}, headers=headers("ana-test")).json()
    say(api, dm["id"], "Lunch?")
    home = api.get("/api/v2/threads/home/human:ben", headers=headers("ben-test")).json()
    rail = listed(api, "rail", "ben-test")
    assert ids(rail["threads"]) == [alpha["id"], beta["id"], gamma["id"]]
    assert rail["pinned"] == [] and rail["next_cursor"] is None
    listed_ids = ids(rail["pinned"] + rail["threads"])
    assert dm["id"] not in listed_ids and home["id"] not in listed_ids and zeta["id"] not in listed_ids
    assert dm["id"] in rail["catch_up_ids"]  # the DM's unread is Catch up's, not a rail row
    assert rail["dms"] == {"human:ana": 1} and rail["catch_up"] == len(rail["catch_up_ids"])
    # The first page says the change number it is as of: a stream resuming there misses nothing; later pages leave it out.
    assert rail["seq"] == cursor(api)
    followed = api.put(f"/api/v2/threads/{zeta['id']}/follow", json={}, headers=headers("ben-test"))
    assert followed.status_code == 200, followed.text
    seen, page = [], listed(api, "rail", "ben-test", limit=1)
    while True:
        seen += ids(page["threads"])
        if not page["next_cursor"]:
            break
        page = listed(api, "rail", "ben-test", limit=1, cursor=page["next_cursor"])
        assert page["pinned"] == [] and page["catch_up"] is None and page["catch_up_ids"] == [] and page["dms"] == {}
        assert "seq" not in page
    assert seen == [alpha["id"], beta["id"], gamma["id"], zeta["id"]]
    assert api.get("/api/v2/threads/rail", params={"cursor": "nope"}, headers=headers("ben-test")).status_code == 422


def test_a_hidden_thread_leaves_no_trace_in_the_rail_browse_or_catch_up(api):
    secret = new_thread(api, title="Launch secret", members=())
    say(api, secret["id"], "Board only")
    everyone(api, secret["id"], True)
    hall = new_thread(api, title="Open house", audience="company")
    say(api, hall["id"], "Welcome all")
    for path in ("rail", "browse", "catch-up"):
        body = listed(api, path, "cara-test")
        assert secret["id"] not in str(body) and "Launch secret" not in str(body) and "Board only" not in str(body)
    browse = listed(api, "browse", "cara-test")["threads"]
    assert ids(browse) == [hall["id"]] and browse[0]["member_count"] >= 1
    assert ids(listed(api, "browse", "cara-test", q="OPEN")["threads"]) == [hall["id"]]
    assert listed(api, "browse", "cara-test", q="100%")["threads"] == []
    assert listed(api, "browse", "ana-test")["threads"] == []  # ana is in it, so it is not Browse's
    api.put(f"/api/v2/threads/{hall['id']}/follow", json={}, headers=headers("cara-test"))
    assert listed(api, "browse", "cara-test")["threads"] == []
    assert hall["id"] in ids(listed(api, "rail", "cara-test")["threads"])


def test_catch_up_puts_mentions_first_shows_new_messages_in_tree_order_and_pages(api):
    plain = new_thread(api, title="Plain")
    first = say(api, plain["id"], "First topic")
    say(api, plain["id"], "Second topic")
    sub = new_thread(api, title="Under", members=(), parent_message_id=first["id"])
    say(api, sub["id"], "Under the first")
    asked = new_thread(api, title="Asked")
    post_as(api, asked["id"], "human:ana", "Can you check this?", to_actor="human:ben")
    caught = new_thread(api, title="Read")
    say(api, caught["id"], "Already seen")
    read_up(api, caught["id"], "ben-test")
    quiet = new_thread(api, title="Bots only")
    post_as(api, quiet["id"], "bot:ops", "Indexing finished")
    body = listed(api, "catch-up", "ben-test")
    assert [it["thread"]["id"] for it in body["items"]] == [asked["id"], plain["id"]]
    assert body["count"] == 2 and body["next_cursor"] is None
    assert body["items"][0]["mention"] is True and body["items"][1]["mention"] is False
    item = body["items"][1]
    assert [m["body"] for m in item["messages"]] == ["First topic", "Under the first", "Second topic"]
    assert [m["depth"] for m in item["messages"]] == [0, 1, 0]
    assert item["new_count"] == 3 and item["more"] == 0
    rail = listed(api, "rail", "ben-test")
    assert rail["catch_up"] == 2 and sorted(rail["catch_up_ids"]) == sorted([asked["id"], plain["id"]])
    page = listed(api, "catch-up", "ben-test", limit=1)
    assert [it["thread"]["id"] for it in page["items"]] == [asked["id"]] and page["count"] == 2
    rest = listed(api, "catch-up", "ben-test", limit=1, cursor=page["next_cursor"])
    assert [it["thread"]["id"] for it in rest["items"]] == [plain["id"]] and rest["next_cursor"] is None
    # Muting leaves a thread out unless it mentions the reader; reading it all clears it.
    api.put(f"/api/v2/threads/{plain['id']}/follow", json={"notify": "muted"}, headers=headers("ben-test"))
    assert [it["thread"]["id"] for it in listed(api, "catch-up", "ben-test")["items"]] == [asked["id"]]
    assert listed(api, "catch-up", "cara-test")["items"] == []


def test_catch_up_shows_twenty_messages_counts_the_rest_and_caps_its_count(api, monkeypatch):
    busy = new_thread(api, title="Busy")
    for n in range(23):
        say(api, busy["id"], f"Update {n}")
    other = new_thread(api, title="Other")
    say(api, other["id"], "Hello")
    body = listed(api, "catch-up", "ben-test")
    item = next(it for it in body["items"] if it["thread"]["id"] == busy["id"])
    assert len(item["messages"]) == thread_rail.CATCH_UP_MESSAGES and item["more"] == 3
    assert [m["body"] for m in item["messages"]][:2] == ["Update 0", "Update 1"]
    monkeypatch.setattr(thread_rail, "CATCH_UP_SHOWN", 1)
    capped = listed(api, "catch-up", "ben-test")
    assert capped["count"] == 1 and len(capped["items"]) == 2


def test_every_list_keeps_to_its_byte_budget_and_its_cursor_still_reaches_every_row(api, monkeypatch):
    made = [new_thread(api, title=f"Thread {n}", audience="company") for n in range(4)]
    for thread in made:  # ben joins first: joining reads up to now
        api.put(f"/api/v2/threads/{thread['id']}/follow", json={}, headers=headers("ben-test"))
        say(api, thread["id"], "x" * 400)
    monkeypatch.setattr(threads, "MAX_PAGE_BYTES", 2400)
    for path, key in (("rail", "threads"), ("catch-up", "items")):
        seen, page = [], listed(api, path, "ben-test")
        assert len(page[key]) < len(made) and page["next_cursor"]
        while True:
            seen += [r.get("thread", r)["id"] for r in page[key]]
            if not page["next_cursor"]:
                break
            page = listed(api, path, "ben-test", cursor=page["next_cursor"])
        assert sorted(seen) == sorted(ids(made))
    seen, page = [], listed(api, "browse", "cara-test")
    assert len(page["threads"]) < len(made)
    while True:
        seen += ids(page["threads"])
        if not page["next_cursor"]:
            break
        page = listed(api, "browse", "cara-test", cursor=page["next_cursor"])
    assert sorted(seen) == sorted(ids(made))


def test_a_group_chat_needs_a_name_and_a_bot_is_told_how_to_give_one(api):
    for path, payload in (
        ("/api/v2/threads", {"audience": "members", "members": ["human:ben"]}),
        ("/api/v2/threads", {"audience": "company", "title": "  "}),
        ("/api/v2/threads/dm", {"members": ["human:ben", "human:cara"]}),
    ):
        refused = api.post(path, json=payload, headers=headers("ana-test"))
        assert refused.status_code == 422, refused.text
        assert refused.json()["error"]["code"] == "name_required"
        assert refused.json()["error"]["detail"] == threads.NAME_REQUIRED
    assert (
        api.post("/api/v2/threads/dm", json={"members": ["human:ben"]}, headers=headers("ana-test")).status_code == 200
    )
    with api.app.state.store.transaction() as c:
        with pytest.raises(Problem) as caught:
            threads.dm(c, "bot:ops", ["human:ben", "human:cara"])
    assert caught.value.code == "name_required" and "tico_thread_dm_group" in caught.value.detail
    with api.app.state.store.read() as c:
        assert (
            c.execute("SELECT COUNT(*) FROM conversations WHERE audience='personal' AND owner_id='bot:ops'").fetchone()[
                0
            ]
            == 0
        )


def test_pin_for_members_pins_the_new_thread_for_each_person_in_it(api):
    thread = new_thread(api, title="Launch", members=("human:ben", "bot:ops"), pin_for_members=True)
    assert thread["me"]["pinned"] is True
    assert api.get(f"/api/v2/threads/{thread['id']}", headers=headers("ben-test")).json()["me"]["pinned"] is True
    with api.app.state.store.read() as c:
        actors = {
            r[0] for r in c.execute("SELECT actor FROM thread_pins WHERE thread_id=? AND pinned=1", (thread["id"],))
        }
    assert actors == {"human:ana", "human:ben"}


def test_the_sidebar_counts_unread_in_each_one_person_dm(api):
    dm = api.get("/api/v2/threads/dm", params={"with": "human:ben"}, headers=headers("ana-test")).json()
    say(api, dm["id"], "Lunch?")
    say(api, dm["id"], "Noon works")
    first = api.get("/api/v2/threads", headers=headers("ben-test")).json()
    assert first["person_dms"] == {"human:ana": 2} and "bot_dms" in first


def test_the_sidebar_counts_unread_from_the_assistant_in_main_alone(api):
    """Another Assistant thread is the Assistant's own list's: the Team tab's count for it is Main's."""
    main = api.get("/api/v2/assistant", headers=headers("ana-test")).json()["room_id"]
    side = api.post("/api/v2/assistant/threads", json={}, headers=headers("ana-test")).json()["id"]
    for room in (main, side):
        sent = api.post("/api/v2/assistant/messages", json={"text": "Hi", "thread": room}, headers=headers("ana-test"))
        assert sent.status_code == 200, sent.text
    with api.app.state.store.transaction() as c:
        for room, replies in ((main, 1), (side, 2)):
            for _ in range(replies):
                H._write_message(
                    c,
                    "bot:assistant",
                    "human:ana",
                    "Done",
                    H.conversation(c, room),
                    "say",
                    {},
                    None,
                    None,
                    delivered_at=H.now(),
                )
    with api.app.state.store.read_transaction() as c:
        pairs = threads._one_dm_pairs(c, threads.viewer(api.app.state.auth, who(api, "ana-test")))
    assert pairs.get(main) == "bot:assistant" and side not in pairs
    assert api.get("/api/v2/threads", headers=headers("ana-test")).json()["bot_dms"].get("bot:assistant") == 1


def test_assistant_threads_beside_main_are_left_out_of_the_lists_and_search_before_they_page(api):
    """The sidebar, the archived list and message search leave out an Assistant thread beside Main and its sub-threads,
    in their SQL, so they never take a page's place; Main shows as it did."""
    main = api.get("/api/v2/assistant", headers=headers("ana-test")).json()["room_id"]
    side = api.post("/api/v2/assistant/threads", json={}, headers=headers("ana-test")).json()["id"]
    gone = api.post("/api/v2/assistant/threads", json={}, headers=headers("ana-test")).json()["id"]
    for room in (main, side, gone):
        sent = api.post(
            "/api/v2/assistant/messages", json={"text": "zebrafish budget", "thread": room}, headers=headers("ana-test")
        )
        assert sent.status_code == 200, sent.text
    opener = post_as(api, side, "human:ana", "zebrafish notes")
    post_as(api, side, "human:ana", "zebrafish in a sub-thread", parent_message_id=opener["id"])
    assert api.patch(f"/api/v2/threads/{gone}", json={"archived": True}, headers=headers()).status_code == 200
    archived = new_thread(api, title="Old plan")
    assert api.patch(f"/api/v2/threads/{archived['id']}", json={"archived": True}, headers=headers()).status_code == 200

    page = api.get("/api/v2/threads", params={"limit": 1}, headers=headers("ana-test")).json()
    listed = {t["id"] for key in ("attention", "threads", "dms") for t in page.get(key) or []}
    assert main in listed and not listed & {side, gone}
    shelf = api.get("/api/v2/threads/archived", headers=headers("ana-test")).json()["threads"]
    assert [t["id"] for t in shelf] == [archived["id"]]
    found = api.get("/api/v2/threads/search", params={"q": "zebrafish"}, headers=headers("ana-test")).json()["hits"]
    assert found and {h["thread_id"] for h in found} == {main}


@pytest.mark.parametrize("read_list", [thread_rail.rail, threads.sidebar])
def test_a_list_summarizes_its_roots_and_one_person_dms_in_one_statement(api, read_list):
    root = new_thread(api)
    say(api, root["id"], "Budget is ready")
    dm = group_dm(api, ["human:ben"], "Lunch")
    anchor = say(api, dm["id"], "Lunch?")
    read_up(api, dm["id"], "ben-test")
    reply = say(api, dm["id"], "Noon works", parent_message_id=anchor["id"])
    seen = []
    with api.app.state.store.read_transaction() as c:
        v = threads.viewer(api.app.state.auth, who(api, "ben-test"))
        c.set_trace_callback(seen.append)
        try:
            result = read_list(c, v)
        finally:
            c.set_trace_callback(None)
    row = next(r for r in result["threads"] if r["id"] == root["id"])
    assert row["me"]["unread"] == 1
    counts = result["dms"] if read_list is thread_rail.rail else result["person_dms"]
    assert counts == {"human:ana": 1} and reply["thread_id"] != dm["id"]
    summaries = [q for q in seen if "AS active, COUNT(m.seq)" in q or q.startswith("SELECT s.root_id AS root")]
    assert len(summaries) == 1, summaries


def test_subtree_unread_counts_a_delivery_in_any_state_once_and_leaves_out_bot_history(api):
    root = new_thread(api, members=("human:ben", "bot:ops"))
    human = post_as(api, root["id"], "human:ana", "@ben please check.", to_actor="human:ben")
    bot = post_as(api, root["id"], "bot:ops", "Numbers are ready", to_actor="human:ben")
    post_as(api, root["id"], "bot:ops", "Indexing finished")  # his @mention made him a live follower: it counts
    post_as(api, root["id"], "human:ana", "Imported note", refs={"import": "history"})
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE message_deliveries SET state='moot' WHERE message_id=? AND recipient='human:ben'", (bot["id"],)
        )
    with api.app.state.store.read_transaction() as c:
        v = threads.viewer(api.app.state.auth, who(api, "ben-test"))
        summary = threads.subtree_summaries(c, v, [root["id"]])[root["id"]]
        assert summary["unread"] == 3 and summary["new_at"] is None
        assert thread_rail._readable_new(c, v, [root["id"]], [100]) == {root["id"]: (3, True)}
        assert (
            c.execute(
                "SELECT COUNT(*) FROM message_deliveries WHERE message_id=? AND recipient='human:ben'", (human["id"],)
            ).fetchone()[0]
            == 1
        )  # the human half must not count its delivery again


def test_a_pin_event_goes_to_its_reader_and_a_pin_for_everyone_to_everyone_who_reads_it(api):
    thread = new_thread(api, members=("human:ben", "human:cara"))
    hidden = new_thread(api, title="Hidden", members=())
    after = cursor(api)
    pin(api, thread["id"], "ben-test")
    everyone(api, hidden["id"], True)

    def pins(token):
        return [d for _, topic, d in read_as(api, who(api, token), after, ("threads",)) if d.get("kind") == "pinned"]

    assert [(d["thread_id"], d["actor"], d["pinned"]) for d in pins("ben-test")] == [(thread["id"], "human:ben", True)]
    assert pins("cara-test") == []  # ben's pin is his alone; the hidden thread is not hers to read
    after = cursor(api)
    everyone(api, thread["id"], True)
    sent = pins("cara-test")
    assert [(d["thread_id"], d["pinned"], d["pinned_for_everyone"]) for d in sent] == [(thread["id"], True, True)]


def test_catch_up_leaves_out_bot_chatter_own_messages_and_muted_threads_and_a_task_needs_a_mention(api):
    with api.app.state.store.transaction() as c:
        made = H.task_create(
            c, "human:ben", "Budget review", "Details.", "human:ben", requester_actor="human:ana", lint=False
        )
    task = made["conversation_id"]
    # Ben owns the task and follows it; at `mentions` a bot's post there reaches him only when it names him.
    r = api.put(
        f"/api/v2/tasks/{made['id']}/followers",
        json={"following": True, "notify": "mentions"},
        headers=headers("ben-test"),
    )
    assert r.status_code == 200, r.text
    post_as(api, task, "bot:ops", "The draft is in the doc.", to_actor="human:ben")
    chatter = new_thread(api, title="Chatter")
    post_as(api, chatter["id"], "bot:ops", "Indexing finished")
    own = new_thread(api, title="Mine")
    say(api, own["id"], "My own note", token="ben-test")
    muted = new_thread(api, title="Muted")
    api.put(f"/api/v2/threads/{muted['id']}/follow", json={"notify": "muted"}, headers=headers("ben-test"))
    say(api, muted["id"], "A plain update")

    def items():
        return [it["thread"]["id"] for it in listed(api, "catch-up", "ben-test")["items"]]

    assert items() == []
    post_as(api, task, "bot:ops", "@ben the total needs your check.", to_actor="human:ben")
    post_as(api, muted["id"], "human:ana", "@ben can you look?", to_actor="human:ben")
    assert sorted(items()) == sorted([task, muted["id"]])


def test_an_old_unnamed_group_dm_still_opens_shows_in_the_rail_and_takes_posts(api):
    made = group_dm(api, ["human:ben", "human:cara"], "Temp")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET subject='' WHERE id=?", (made["id"],))  # the way old data looks
        assert threads.dm(c, "human:ana", ["human:ben", "human:cara"])["id"] == made["id"]
    assert made["id"] in ids(listed(api, "rail", "ben-test")["threads"])
    say(api, made["id"], "Still here")
    again = api.post(
        "/api/v2/threads/dm",
        json={"members": ["human:cara", "human:ben"], "body": "And again"},
        headers=headers("ana-test"),
    )
    assert again.status_code == 200 and again.json()["id"] == made["id"]


def test_an_activity_event_says_whether_its_message_is_unread_for_each_viewer(api):
    thread = new_thread(api, members=("human:ben", "human:cara"))
    after = cursor(api)
    say(api, thread["id"], "A person's update")

    def activity(token):
        return [
            d
            for _, topic, d in read_as(api, who(api, token), after, ("threads",))
            if d.get("kind") == "activity" and d["thread_id"] == thread["id"]
        ]

    assert [d["unread"] for d in activity("ben-test")] == [True]
    assert [d["unread"] for d in activity("ana-test")] == [False]  # one's own message
    after = cursor(api)
    post_as(api, thread["id"], "bot:ops", "Indexing finished")
    assert [d["unread"] for d in activity("ben-test")] == [False]  # bot activity alone
    after = cursor(api)
    post_as(api, thread["id"], "bot:ops", "@ben please check", to_actor="human:ben")
    assert [d["unread"] for d in activity("ben-test")] == [True]
    assert [d["unread"] for d in activity("cara-test")] == [False]


def test_a_hundred_long_pins_page_through_the_cursor_and_none_is_lost(api, monkeypatch):
    with api.app.state.store.transaction() as c:
        made = [
            threads.create(c, "human:ana", title=f"Pinned {n:03d} " + "x" * 1500, audience="company")["id"]
            for n in range(100)
        ]
        c.executemany(
            "INSERT INTO thread_pins(id,thread_id,actor,pinned,created_at,updated_at) "
            "VALUES(?,?,'human:ben',1,'2026-11-03','2026-11-03')",
            [("pin-" + t, t) for t in made],
        )
    joined = new_thread(api, title="Joined")
    monkeypatch.setattr(threads, "MAX_PAGE_BYTES", 60000)  # a quarter of it holds about ten of these rows
    pinned, rest, page, pages = [], [], listed(api, "rail", "ben-test"), 1
    while True:
        pinned += ids(page["pinned"])
        rest += ids(page["threads"])
        if not page["next_cursor"]:
            break
        page, pages = listed(api, "rail", "ben-test", cursor=page["next_cursor"]), pages + 1
    assert pages > 1, len(pinned)
    assert pinned == made and rest == [joined["id"]]


def test_catch_up_previews_in_tree_order_and_counts_every_other_new_message(api):
    thread = new_thread(api, title="Long")
    first = say(api, thread["id"], "Message 0")
    for n in range(1, 31):
        say(api, thread["id"], f"Message {n}")
    sub = new_thread(api, title="Under", members=(), parent_message_id=first["id"])
    say(api, sub["id"], "A late reply under the first")
    item = listed(api, "catch-up", "ben-test")["items"][0]
    assert [m["body"] for m in item["messages"]][:3] == ["Message 0", "A late reply under the first", "Message 1"]
    assert len(item["messages"]) == thread_rail.CATCH_UP_MESSAGES and item["more"] == 32 - 20


def test_catch_up_cuts_a_long_text_and_keeps_each_card_to_the_page_budget(api, monkeypatch):
    big = new_thread(api, title="Big")
    say(api, big["id"], "y" * (thread_rail.CATCH_UP_BODY + 500))
    for n in range(10):
        say(api, big["id"], f"{n} " + "z" * 900)
    other = new_thread(api, title="Other")
    say(api, other["id"], "Hello")
    first = listed(api, "catch-up", "ben-test")["items"]
    card = next(it for it in first if it["thread"]["id"] == big["id"])
    assert card["messages"][0]["clipped"] is True and len(card["messages"][0]["body"]) <= thread_rail.CATCH_UP_BODY + 1
    monkeypatch.setattr(threads, "MAX_PAGE_BYTES", 12000)
    page = listed(api, "catch-up", "ben-test")
    card = page["items"][0]
    assert card["thread"]["id"] == other["id"] or len(card["messages"]) < 11
    assert len(json.dumps(page)) < 12000 + 2000
    shown = next((it for it in page["items"] if it["thread"]["id"] == big["id"]), None)
    if shown:
        assert len(shown["messages"]) + shown["more"] == 11


def private_ref(api):
    """A private task of cara's that ben may not read: a person's post that names it is hidden from ben."""
    from backend.tests.helpers.api import unrelated_task_managers

    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
        return H.task_create(c, "human:cara", "Private plan", "Details.", "human:cara", private=True, lint=False)["id"]


def test_catch_up_counts_only_the_new_messages_the_reader_may_read(api):
    secret = private_ref(api)

    def hidden(thread_id, text, **kw):
        return post_as(api, thread_id, "human:cara", text, refs={"task": secret}, **kw)

    quiet = new_thread(api, title="Quiet", members=("human:ben", "human:cara"))
    first = hidden(quiet["id"], "Private numbers")
    hidden(quiet["id"], "@ben private numbers", to_actor="human:ben")
    with api.app.state.store.read() as c:
        assert H.message(c, first["id"])["restricted"] == 1
    body, rail = listed(api, "catch-up", "ben-test"), listed(api, "rail", "ben-test")
    assert body["items"] == [] and body["count"] == 0
    assert rail["catch_up"] == 0 and rail["catch_up_ids"] == []
    # 26 hidden ahead of the first one ben reads, and 20 he reads in all.
    mixed = new_thread(api, title="Mixed", members=("human:ben", "human:cara"))
    for n in range(26):
        hidden(mixed["id"], f"Private {n}")
    say(api, mixed["id"], "Visible 0")
    for n in range(26, 30):
        hidden(mixed["id"], f"Private {n}")
    for n in range(1, 20):
        say(api, mixed["id"], f"Visible {n}")
    body = listed(api, "catch-up", "ben-test")
    [item] = body["items"]
    assert item["thread"]["id"] == mixed["id"] and body["count"] == 1
    assert [m["body"] for m in item["messages"]] == [f"Visible {n}" for n in range(20)]
    assert item["new_count"] == 20 and item["more"] == 0
    assert "Private" not in json.dumps(body)
    assert listed(api, "rail", "ben-test")["catch_up_ids"] == [mixed["id"]]


def test_an_activity_event_counts_every_unread_message_it_stands_for(api):
    thread = new_thread(api, members=("human:ben", "human:cara"))
    after = cursor(api)
    say(api, thread["id"], "One")
    say(api, thread["id"], "Two")
    post_as(api, thread["id"], "bot:ops", "Indexing finished")  # a bot's post: unread only for its followers

    def activity(token):
        return [
            (d["unread"], d["unread_count"])
            for _, topic, d in read_as(api, who(api, token), after, ("threads",))
            if d.get("kind") == "activity" and d["thread_id"] == thread["id"]
        ]

    assert activity("ben-test") == [(True, 2)]
    assert activity("ana-test") == [(True, 1)], "Ana started the thread, so she follows it"


def test_held_writes_are_read_from_the_readers_own_candidates_through_an_index(api):
    from backend import org_rule_check
    from backend.tests.helpers.thread_seed import hold

    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ben' WHERE bot='finance'")
    for _ in range(30):
        hold(api, reviewer="human:ana", author="human:cara", operation="threads")  # not ben's
    mine = hold(api, reviewer="human:ben", author="human:cara", operation="threads")
    for_him = hold(api, reviewer="human:ana", author="bot:finance", operation="threads")
    seen = []
    with api.app.state.store.read() as c:
        c.set_trace_callback(seen.append)
        try:
            found = org_rule_check.held_for(c, who(api, "ben-test"), ("threads",))
        finally:
            c.set_trace_callback(None)
        assert sorted(h["id"] for h in found) == sorted([mine, for_him])
        assert len(org_rule_check.held_for(c, who(api, "ben-test"), ("threads",), limit=1)) == 1
        [sql] = [s for s in seen if "FROM org_rule_holds" in s and "UNION" in s]
        plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql)]
    assert not any(p.startswith("SCAN org_rule_holds") for p in plan), plan
    assert any("org_rule_holds_reviewer" in p for p in plan) and any("org_rule_holds_author" in p for p in plan), plan


def test_catch_up_counts_each_open_mention_once(api):
    asked = new_thread(api, title="Asked")
    for n in range(30):
        post_as(api, asked["id"], "human:ana", f"@ben question {n}", to_actor="human:ben")
    [item] = listed(api, "catch-up", "ben-test")["items"]
    assert item["new_count"] == 30 and len(item["messages"]) == 20 and item["more"] == 10


def test_catch_up_sends_a_message_with_huge_refs_clipped_to_fit_the_page(api, monkeypatch):
    heavy = new_thread(api, title="Heavy")
    posted = say(api, heavy["id"], "Short")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET refs=? WHERE id=?", (json.dumps({"note": "r" * 30000}), posted["id"]))
    monkeypatch.setattr(threads, "MAX_PAGE_BYTES", 20000)
    body = listed(api, "catch-up", "ben-test")
    card = next(it for it in body["items"] if it["thread"]["id"] == heavy["id"])
    assert card["messages"][0]["clipped"] is True and card["messages"][0]["refs"] == {}
    assert len(json.dumps(body)) < 20000


def test_catch_up_scans_its_allowance_once_over_all_its_pages_and_muted_roots_take_none(api, monkeypatch):
    monkeypatch.setattr(thread_rail, "CATCH_UP_SCAN", 3)
    monkeypatch.setattr(thread_rail, "CATCH_UP_BATCH", 2)
    made = []
    for n in range(6):
        thread = new_thread(api, title=f"Root {n}")
        if n in (2, 3):
            api.put(f"/api/v2/threads/{thread['id']}/follow", json={"notify": "muted"}, headers=headers("ben-test"))
        else:
            made.append(thread["id"])
        say(api, thread["id"], "News")
    rail = listed(api, "rail", "ben-test")
    assert rail["catch_up"] == 3 and set(rail["catch_up_ids"]) <= set(made)
    seen, page = [], listed(api, "catch-up", "ben-test", limit=1)
    assert page["count"] == 3
    while True:
        seen += [it["thread"]["id"] for it in page["items"]]
        if not page["next_cursor"]:
            break
        page = listed(api, "catch-up", "ben-test", limit=1, cursor=page["next_cursor"])
    assert seen == rail["catch_up_ids"]


def test_the_rail_lists_every_catch_up_chat_it_leaves_out_as_unread_mentions_first(api):
    # On the rail: a members thread with something new. Off it: a 1:1 DM with a bot, a DM with a person, a task's thread
    # that mentions Ben, and a thread pinned for nobody that Ben is in but which is read.
    shared = new_thread(api, title="Budget")
    say(api, shared["id"], "Numbers are in")
    new_thread(api, title="Zeta")
    bot_dm = api.get("/api/v2/threads/dm", params={"with": "bot:ops"}, headers=headers("ben-test")).json()
    post_as(api, bot_dm["id"], "bot:ops", "The deploy finished")
    post_as(api, bot_dm["id"], "bot:ops", "And the smoke test passed")
    person_dm = api.get("/api/v2/threads/dm", params={"with": "human:ben"}, headers=headers("ana-test")).json()
    say(api, person_dm["id"], "Lunch?")
    with api.app.state.store.transaction() as c:
        made = H.task_create(c, "human:ana", "Budget review", "Details.", "human:ana", lint=False)
    post_as(api, made["conversation_id"], "human:ana", "@ben can you check the total?", to_actor="human:ben")
    rail = listed(api, "rail", "ben-test")
    on_rail = set(ids(rail["pinned"] + rail["threads"]))
    unread = rail["unread"]
    # AC-1: every chat Catch up counts is on the rail once, as a thread or as an Unread row.
    assert shared["id"] in on_rail and shared["id"] not in ids(unread)
    assert sorted(ids(unread) + [i for i in rail["catch_up_ids"] if i in on_rail]) == sorted(rail["catch_up_ids"])
    assert rail["catch_up"] == len(rail["catch_up_ids"]) == 4
    # AC-2: the mention first, then newest message first.
    assert ids(unread) == [made["conversation_id"], person_dm["id"], bot_dm["id"]]
    task_row, person_row, bot_row = unread
    assert task_row["mention"] is True and task_row["task_id"] == made["id"] and task_row["audience"] == "task"
    assert task_row["title"] == "Budget review"
    # AC-3: a 1:1 chat names its one other, with the number of new messages.
    assert [m["actor"] for m in bot_row["dm_with"]] == ["bot:ops"] and bot_row["dm_with"][0]["name"]
    assert bot_row["dm_with_count"] == 1 and bot_row["new_count"] == 2
    assert bot_row["mention"] is False and bot_row["home_actor"] is None
    assert person_row["dm_with"][0]["actor"] == "human:ana" and person_row["new_count"] == 1
    # Reading a chat takes it off; a later page has no Unread.
    read_up(api, bot_dm["id"], "ben-test")
    assert bot_dm["id"] not in ids(listed(api, "rail", "ben-test")["unread"])
    page = listed(api, "rail", "ben-test", limit=1)
    assert page["next_cursor"] and listed(api, "rail", "ben-test", limit=1, cursor=page["next_cursor"])["unread"] == []


def test_a_bots_reply_in_its_home_is_unread_until_read_and_its_unprompted_posts_add_nothing(api):
    home = api.get("/api/v2/threads/home/bot:ops", headers=headers("ben-test")).json()
    mine = say(api, home["id"], "Can you check the build?", token="ben-test")
    post_as(api, home["id"], "bot:ops", "Here is what I did today")
    assert home["id"] not in listed(api, "rail", "ben-test")["catch_up_ids"]  # an unprompted post is an Update
    post_as(api, home["id"], "bot:ops", "The build is green", in_reply_to=mine["id"])
    post_as(api, home["id"], "bot:ops", "And the tests too", in_reply_to=mine["id"])
    # Ben follows the Home live, so the bot's next unprompted post reaches him; it still adds no count.
    api.put(f"/api/v2/threads/{home['id']}/follow", json={"notify": "live"}, headers=headers("ben-test"))
    post_as(api, home["id"], "bot:ops", "Another note for the record")
    rail = listed(api, "rail", "ben-test")
    assert rail["catch_up_ids"] == [home["id"]] and rail["catch_up"] == 1
    [row] = rail["unread"]
    assert row["id"] == home["id"] and row["home_actor"] == "bot:ops" and row["audience"] == "home"
    assert row["new_count"] == 2 and row["mention"] is False
    # Read, it leaves Catch up and the rail, though Ben has not written back.
    read_up(api, home["id"], "ben-test")
    rail = listed(api, "rail", "ben-test")
    assert rail["catch_up_ids"] == [] and rail["unread"] == [] and rail["catch_up"] == 0
    assert listed(api, "catch-up", "ben-test")["items"] == []


def test_one_person_dms_never_read_the_rooms_of_the_tasks_one_follows(api):
    dm = api.get("/api/v2/threads/dm", params={"with": "human:ben"}, headers=headers("ana-test")).json()
    say(api, dm["id"], "Lunch?")
    task = api.post(
        "/api/v2/tasks", json={"owner": "ops", "title": "Review the sample budget"}, headers=headers("ben-test")
    ).json()["task"]
    with api.app.state.store.transaction() as c:
        room = c.execute(
            "SELECT id FROM conversations WHERE task_id=? AND parent_id IS NULL", (task["id"],)
        ).fetchone()[0]
        # Simulate a pre-migration NULL-audience task room, then run the Wave 1a-2 backfill migration.
        c.execute("UPDATE conversations SET audience=NULL, kind='task' WHERE id=?", (room,))
        import importlib

        importlib.import_module("backend.migrations.20261204210000_backfill_null_thread_audiences").up(c)
        assert c.execute("SELECT audience FROM conversations WHERE id=?", (room,)).fetchone()[0] == "task"
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
            "VALUES(?,?,'human:ben',1,'live','manual',?,?)",
            (H.new_id(), room, H.now(), H.now()),
        )
    seen = []
    with api.app.state.store.read_transaction() as c:
        v = threads.viewer(api.app.state.auth, who(api, "ben-test"))
        c.set_trace_callback(seen.append)
        try:
            pairs = threads._one_dm_pairs(c, v)
        finally:
            c.set_trace_callback(None)
    assert "human:ana" in pairs.values() and room not in pairs
    assert not [q for q in seen if room in q], [q for q in seen if room in q]


def _runner(api):
    """The runner every seeded run names (the batched checks' runs, each from its own run)."""
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('rn','Mac','ana','th',?)", (H.now(),)
        )


def _home_count(api, home_id, token="ben-test"):
    rows = [r for r in get(api, "threads/rail", token)["unread"] if r["id"] == home_id]
    return rows[0]["new_count"] if rows else 0


def test_a_reply_whose_run_read_a_refused_page_stays_hidden_on_every_load(api, monkeypatch):
    """AC-2 (spec P09): a reply inherits the file refusal of what its run read (task_privacy.attempt_pages_readable).
    With the page deleted after the run, that reply is hidden on the first load after a provenance change (runs primed
    whole) and on the loads after it (only the runs' messages primed), the same as with no priming at all; and again
    once the Home holds shared-room history, where every message takes the whole check."""
    _runner(api)
    _, attempt = turn(api)
    fid = new_page(api, attempt).json()["page"]["file_id"]
    home = bot_home(api, "bot:ops")
    seed_replies(api, home["id"], 3, "pg")
    with api.app.state.store.transaction() as c:
        named = threads.post(c, "human:ben", home["id"], "See the page", refs={"target": {"file": fid}})
        c.execute("INSERT INTO attempt_inputs(attempt_id,message_id) VALUES('run-pg-0',?)", (named["id"],))
        c.execute("UPDATE bot_files SET state='deleted' WHERE id=?", (fid,))
    primed = thread_rail._prime

    def loads():
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE provenance_clock SET value=value+1 WHERE id=1")
        return [_home_count(api, home["id"]) for _ in range(3)]

    for legacy in (False, True):
        if legacy:
            with api.app.state.store.transaction() as c:
                c.execute("UPDATE messages SET legacy_audience='shared:ops', restricted=1 WHERE id=?", (named["id"],))
        monkeypatch.setattr(thread_rail, "_prime", primed)
        batched = loads()
        monkeypatch.setattr(thread_rail, "_prime", lambda c, rows: None)
        alone = loads()
        assert batched == alone, (legacy, batched, alone)
        assert batched == [2, 2, 2], (legacy, batched)  # the reply whose run read the deleted page is hidden


def _revived(api, actor):
    with api.app.state.store.read_transaction() as c:
        return threads.revived_roots(c, threads.actor_viewer(c, actor))


def test_a_post_in_a_sub_thread_the_reader_may_not_read_does_not_bring_its_task_back(api, monkeypatch):
    """A sub-thread can be narrower than its root (its own task), and the batched revival check reads each post's own
    thread: Ben may read the finished task's root but not the sub-thread that names Ana's private task, so a bot's post
    there after the finish brings the root back for Ana and not for him, with priming and without."""
    _runner(api)
    with api.app.state.store.transaction() as c:
        secret = H.task_create(c, "human:ana", "Private", "Secret", "human:ana", private=True, lint=False)
        # No body: it would be a first chat message after the backdated finish (see seed_finished_task_replies).
        task = H.task_create(c, "human:ana", "Finished sub", "", "human:ben", lint=False)
        [root] = c.execute(
            "SELECT id FROM conversations WHERE task_id=? AND parent_id IS NULL", (task["id"],)
        ).fetchone()
        asked = threads.post(c, "human:ben", root, "Status?")
        H.task_done(c, "human:ana", task["id"], "Done.", seen_version=H.task(c, task["id"])["version"])
        c.execute("UPDATE messages SET created_at=? WHERE id=?", (EARLIER, asked["id"]))
        c.execute("UPDATE history_events SET created_at=? WHERE subject_id=?", (EARLIER, task["id"]))
        side = threads.sub_thread(c, "human:ana", asked["id"])["id"]
        c.execute("UPDATE conversations SET task_id=? WHERE id=?", (secret["id"], side))
        bot_reply(c, "ops", side, "sub", asked, task_id=task["id"])
        c.execute("UPDATE messages SET restricted=1")
    batched = {a: _revived(api, a) for a in ("human:ben", "human:ana")}
    monkeypatch.setattr(read_cache, "cache", lambda c: None)
    assert {a: _revived(api, a) for a in batched} == batched
    assert root not in batched["human:ben"] and root in batched["human:ana"], batched


READERS = {"human:ana": "ana-test", "human:ben": "ben-test", "human:cara": "cara-test"}
_NEW_LEGACY = "(CASE WHEN r.kind='task' AND r.task_id IS NOT NULL THEN 1 ELSE CASE COALESCE(r.scope,'direct')"
_NEW_LEGACY_END = " END END) ELSE CASE r.audience"


def old_readable_sql(sql):
    """readable_sql as it was: a legacy root's scope (and participants) read first, then whether it is a task room."""
    if _NEW_LEGACY not in sql:
        return sql
    start = sql.index(_NEW_LEGACY)
    end = sql.index(_NEW_LEGACY_END, start)
    body = sql[start + len(_NEW_LEGACY) : end]
    return (
        f"{sql[:start]}(CASE COALESCE(r.scope,'direct'){body} END OR (r.kind='task' AND r.task_id IS NOT NULL))"
        f"{sql[end + len(' END END)') :]}"
    )


def old_rail_lists(c, v, marks):
    """The rail's two lists as they were: every open root, the finished-task check first."""
    kind, readable = thread_rail._RAIL_KIND, threads.readable_sql(c, v, "r")
    base = [thread_rail.root_open(c, v, f"{kind} AND {readable}"), kind, readable]
    pinned = thread_rail.PINNED_SQL
    return (
        "conversations r",
        " AND ".join([*base, pinned]),
        " AND ".join([*base, thread_rail._in(marks), f"NOT {pinned}"]),
    )


def old_browse_where(c, v, marks):
    """Browse as it was: every root, the finished-task check over every company and team root first."""
    company = f"{thread_rail._audience()} IN ('company','team')"
    readable = threads.readable_sql(c, v, "r")
    return "conversations r", [thread_rail.root_open(c, v, company), company, readable, f"NOT {thread_rail._in(marks)}"]


def old_passing(real):
    """Catch up's walk with every open root as its candidates, not only the ones that may hold something new."""

    def passing(c, terms, args):
        if len(terms) > 1:  # the walk's first pass: something new, the reader's own, not muted
            roots = [row[0] for row in c.execute(f"SELECT r.id FROM conversations r WHERE {thread_rail.OPEN_ROOT}")]
            args = {**args, "maybe_new": json.dumps(roots)}
        return real(c, terms, args)

    return passing


def old_open_tasks(c, v, order):
    """Every finished task's thread in the company checked before the walk lists its first root."""
    shown = {row[0] for row in c.execute(f"SELECT r.id FROM conversations r WHERE {thread_rail.root_open(c, v)}")}
    return (row for row in order if row[0] in shown)


def _root(c, task_id):
    return c.execute("SELECT id FROM conversations WHERE task_id=? AND parent_id IS NULL", (task_id,)).fetchone()[0]


def _finish(c, task_id):
    H.task_done(c, "human:ana", task_id, "Done.", seen_version=H.task(c, task_id)["version"])
    c.execute("UPDATE history_events SET created_at=? WHERE subject_id=?", (EARLIER, task_id))


def _seed(api):
    """Threads of every kind the rail and Catch up list or leave out, read by each reader differently."""
    _runner(api)
    seed_finished_task_replies(api, 3, "rb")  # ben's finished tasks, each brought back by bot:ops's reply
    seed_finished_task_replies(api, 2, "rc", owner="human:cara")
    with api.app.state.store.transaction() as c:
        made = []
        for i, (who, audience) in enumerate(
            [("human:ana", "company"), ("human:ben", "company"), ("human:ana", "members"), ("human:cara", "members")]
            + [("human:ana", "company"), ("human:cara", "members"), ("human:ben", "members")]
        ):
            out = threads.post(
                c, who, None, f"Hello {i}", start={"title": f"Topic {chr(90 - i)}", "audience": audience}
            )
            made.append(out.get("thread_id") or out.get("conversation_id"))
            if i % 3 == 2:  # an untitled thread (written before titles were required): the lists put it last
                c.execute("UPDATE conversations SET subject='' WHERE id=?", (made[-1],))
        threads.add_member(c, "human:ana", made[2], "human:ben")
        threads.add_member(c, "human:cara", made[3], "human:ana")
        threads.post(c, "human:cara", made[2], "Seen")
        threads.post(c, "human:ana", None, "Group", start={"dm": ["human:ben", "human:cara"], "title": "Trio"})
        threads.post(c, "human:ben", None, "Just us", start={"dm": ["human:cara"], "title": ""})
        thread_rail.pin(c, "human:ben", made[0])
        thread_rail.pin(c, "human:cara", made[3])
        c.execute("UPDATE conversations SET pinned_for_everyone_at=? WHERE id=?", (H.now(), made[1]))
        c.execute("UPDATE conversations SET archived_at=? WHERE id=?", (H.now(), made[4]))
        c.execute("UPDATE conversations SET closed_at=? WHERE id=?", (H.now(), made[5]))
        # Finished tasks: one quiet, one a person posted in since, and two whose threads hold a stored company
        # audience (so the rail's own lists may hold them), one posted in since and one quiet.
        quiet = H.task_create(c, "human:ana", "Quiet", "", "human:ben", lint=False)["id"]
        talked = H.task_create(c, "human:ana", "Talked", "", "human:ben", lint=False)["id"]
        listed = H.task_create(c, "human:ana", "Listed", "", "human:cara", lint=False)["id"]
        unlisted = H.task_create(c, "human:ana", "Unlisted", "", "human:cara", lint=False)["id"]
        for task in (listed, unlisted):
            c.execute("UPDATE conversations SET audience='company' WHERE id=?", (_root(c, task),))
        for task in (quiet, talked, listed, unlisted):
            _finish(c, task)
        threads.post(c, "human:cara", _root(c, talked), "One more thing")
        threads.post(c, "human:ana", _root(c, listed), "Reopened")
        H.task_create(c, "human:ana", "Still open", "", "human:cara", lint=False)
        c.execute("UPDATE messages SET restricted=1 WHERE sender_id LIKE 'bot:%'")


def _pages(api, token, path):
    """Every page of a rail (2 a page, so its cursors are walked) or Catch up, without the snapshot's seq."""
    out, cursor = [], None
    while True:
        query = f"{path}?limit=2" + (f"&cursor={cursor}" if cursor else "")
        page = get(api, query, token)
        page.pop("seq", None)
        out.append(page)
        cursor = page.get("next_cursor")
        if not cursor or len(out) > 30:
            return out


def test_the_open_thread_index_holds_exactly_the_rows_its_terms_name(api):
    """The migration's partial index and thread_rail.OPEN_THREADS name the same rows: a query naming the index (INDEXED
    BY) must AND in its WHERE, and SQLite matches the two term by term."""
    with api.app.state.store.read_transaction() as c:
        [sql] = c.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='conversations_open_thread_titles'"
        ).fetchone()
    where = sql[sql.index(" WHERE ") + len(" WHERE ") :]
    assert " ".join(where.split()) == " ".join(thread_rail.OPEN_THREADS.replace("r.", "").split())
    assert thread_rail._TITLE_ORDER[0].replace("r.", "") in sql and thread_rail._TITLE_ORDER[1].replace("r.", "") in sql


def test_readable_sql_reads_task_rooms_as_before(api):
    """readable_sql tests a legacy task room before its scope and participants, built whole or row by row (per_row),
    and every reader reads the same rows as with the old SQL: legacy rooms of each scope, with and without a task (one
    private to ana), the reader among the participants or not, unreadable participants, and sub-threads under each."""
    _seed(api)
    with api.app.state.store.transaction() as c:
        public = H.task_create(c, "human:ana", "Public", "", "human:ben", lint=False)["id"]
        private = H.task_create(c, "human:ana", "Private", "", "human:ana", private=True, lint=False)["id"]
        shapes = itertools.product(
            ("task", "chat", None),
            (None, public, private),
            ("direct", "personal", "shared"),
            ('["human:ben","bot:ops"]', '["human:cara"]', "not json", None),
        )
        for n, (kind, task, scope, people) in enumerate(shapes):
            c.execute(
                "INSERT INTO conversations(id,kind,task_id,scope,participants,room_key,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (f"legacy-{n}", kind, task, scope, people, f"ops:{n}" if scope == "shared" else None, H.now()),
            )
            c.execute(
                "INSERT INTO conversations(id,kind,task_id,parent_id,root_id,created_at) VALUES(?,?,?,?,?,?)",
                (f"legacy-{n}-sub", "chat", task, f"legacy-{n}", f"legacy-{n}", H.now()),
            )
    with api.app.state.store.read_transaction() as c:
        all_ids = [r[0] for r in c.execute("SELECT id FROM conversations")]
        total = len(all_ids)
        for actor in [*READERS, "bot:ops"]:
            v = threads.actor_viewer(c, actor)
            readable_tasks = [r[0] for r in c.execute("SELECT id FROM tasks") if threads._task_readable(c, v, r[0])]
            task_sql = (
                "SELECT id FROM tasks WHERE id IN ("
                + ",".join("'" + t.replace("'", "''") + "'" for t in readable_tasks)
                + ")"
                if readable_tasks
                else "SELECT id FROM tasks WHERE 0"
            )
            want_scoped = {cid for cid in all_ids if threads.readable(c, v, cid)}
            want_unscoped = {
                r[0] for r in c.execute(f"SELECT id FROM conversations WHERE {threads.readable_sql(c, v, '')}")
            }
            for alias in ("r", "x", ""):
                table = f"conversations {alias}" if alias else "conversations"
                scoped = threads.readable_sql(c, v, alias, tasks=task_sql)
                got_scoped = {r[0] for r in c.execute(f"SELECT id FROM {table} WHERE {scoped}")}
                assert got_scoped == want_scoped, (actor, alias, got_scoped ^ want_scoped)
                new = threads.readable_sql(c, v, alias)
                got = {r[0] for r in c.execute(f"SELECT id FROM {table} WHERE {new}")}
                assert got == want_unscoped, (actor, alias, got ^ want_unscoped)
                assert 0 < len(got) < total, (actor, len(got))
                rows = threads.readable_sql(c, v, alias, per_row=True)
                assert ("rd.id=COALESCE" in rows) == (alias in ("r", "x")), (alias, rows[:200])
                if alias:
                    each = {r[0] for r in c.execute(f"SELECT id FROM {table} WHERE {rows}")}
                    assert each == want_unscoped, (actor, "per_row", each ^ want_unscoped)


def test_the_rail_and_catch_up_answer_as_the_old_sql(api, monkeypatch):
    """Every reader's rail (each page, its cursors, Catch up's count and ids, its Unread rows, its DMs), Catch up and
    Browse are the same from the indexes and with the cheap terms first as from the old SQL: readable_sql's old legacy
    order, every open root with the finished-task check first, and the walk's old term order."""
    _seed(api)
    paths = ("threads/rail", "threads/catch-up", "threads/browse")
    new = {(p, t): _pages(api, t, p) for p in paths for t in READERS.values()}
    real = threads.readable_sql
    monkeypatch.setattr(
        threads, "readable_sql", lambda *a, **kw: old_readable_sql(real(*a, **{**kw, "per_row": False}))
    )
    monkeypatch.setattr(thread_rail, "_rail_lists", old_rail_lists)
    monkeypatch.setattr(thread_rail, "_passing", old_passing(thread_rail._passing))
    monkeypatch.setattr(thread_rail, "_open_tasks", old_open_tasks)
    monkeypatch.setattr(thread_rail, "_browse_where", old_browse_where)
    for (path, token), pages in new.items():
        assert _pages(api, token, path) == pages, f"{path} changed for {token}"
    assert any(p["threads"] for t in READERS.values() for p in new[("threads/browse", t)])  # Browse lists some
    rail = {t: new[("threads/rail", t)] for t in READERS.values()}
    assert len(rail["ana-test"]) > 1, {t: len(p) for t, p in rail.items()}  # its cursors are compared too
    titles = {t: [r["title"] for p in pages for r in p["pinned"] + p["threads"]] for t, pages in rail.items()}
    assert "Listed" in titles["cara-test"] and "Unlisted" not in titles["cara-test"], titles
    assert all(pages[0]["catch_up"] for pages in rail.values()), {t: p[0]["catch_up"] for t, p in rail.items()}


def test_the_rails_lists_read_the_open_thread_index_in_title_order(api):
    """Both title lists read the open-thread index in its order (no sort of every open root), and test the
    finished-task check after the reader's own terms."""
    _seed(api)
    with api.app.state.store.read_transaction() as c:
        v = threads.actor_viewer(c, "human:ben")
        extra, marks = thread_rail._names(v, c)
        source, pinned, listed = thread_rail._rail_lists(c, v, marks)
        assert source == thread_rail.OPEN_THREADS_FROM
        for where in (pinned, listed):
            assert where.rindex("NOT EXISTS (SELECT 1 FROM tasks t") > where.index(thread_rail.PINNED_SQL)
            sql = (
                f"SELECT * FROM (SELECT r.*, {thread_rail._TITLE_ORDER[0]} AS t_blank, {thread_rail._TITLE_ORDER[1]} "
                f"AS t_key FROM {source} WHERE {where}) ORDER BY t_blank, t_key, id LIMIT 20"
            )
            plan = [row[3] for row in c.execute("EXPLAIN QUERY PLAN " + sql, {"me": v.actor, **extra})]
            assert any(re.search(r"\bSCAN r USING INDEX conversations_open_thread_titles\b", p) for p in plan), plan
            assert not any("TEMP B-TREE FOR ORDER BY" in p for p in plan), plan
            # Each row's root and task by id: no statement-long list of every readable root or task.
            assert not [
                p for p in plan if re.match(r"SCAN (r|rd|rt|t|tasks|conversations)\b(?! USING INDEX conv)", p)
            ], plan


def old_subtree_unread_sql(c, v, root_ids):
    """_subtree_unread_sql as it was: the bot half starting at every delivery to the reader."""
    mark, subtree = threads._subtree_mark(c, v), threads._SUBTREE.format(me=":me")
    args = {"me": v.actor, **{f"root{i}": root for i, root in enumerate(root_ids)}}
    marks = ",".join(f":root{i}" for i in range(len(root_ids)))
    columns = (
        "SELECT s.root_id AS root, s.id AS thread, s.last_unread_seq, m.id, m.seq, "
        "(m.restricted=0 AND m.legacy_audience IS NULL) AS plain "
    )
    where = f"s.root_id IN ({marks}) AND {threads._SUBTREE_OPEN} AND s.last_unread_seq>{mark} AND m.seq>{mark}"
    return (
        columns + f"FROM {subtree}CROSS JOIN messages m INDEXED BY messages_thread_human ON "
        f"m.conversation_id=s.id WHERE {where} AND m.sender_id LIKE 'human:%' "
        f"AND {threads.unread_message_sql(me=':me')} UNION ALL "
        + columns
        + "FROM message_deliveries d INDEXED BY message_deliveries_recipient "
        "CROSS JOIN messages m ON m.id=d.message_id "
        f"CROSS JOIN {subtree}WHERE s.id=m.conversation_id AND d.recipient=:me "
        f"AND m.sender_id NOT LIKE 'human:%' AND {where} "
        f"AND {threads.unread_message_sql(me=':me', delivery='d')}",
        args,
    )


def test_unread_candidates_from_the_roots_answer_as_from_the_deliveries(api, monkeypatch):
    """For a reader with many deliveries, the bot half of the unread candidates seeks each open thread's messages past
    the reader's mark and probes the one delivery of each, instead of walking every delivery to them. With every reader
    read that way, each gets the same rows, and the same rail and Catch up, as from the deliveries: bot replies
    delivered to Ben in his Home and in a sub-thread, read part way, some restricted or under a legacy audience,
    deliveries whose own copy of the thread is missing or another thread's, and delivered replies moved to another
    thread since (the message's thread places it). A reader with few deliveries keeps the walk of them."""
    _seed(api)
    ops = bot_home(api, "bot:ops")["id"]
    seed_replies(api, ops, 6, "u")
    with api.app.state.store.transaction() as c:
        asked = threads.post(c, "human:ben", ops, "One more question")
        sub = threads.post(c, "human:ben", ops, "In a branch", parent_message_id=asked["id"])
        branch = sub.get("thread_id") or sub.get("conversation_id")
        for k in range(3):
            threads.post(c, "bot:ops", branch, f"Branch answer {k}", in_reply_to=sub["id"])
        replies = [
            r[0]
            for r in c.execute(
                "SELECT m.id FROM messages m JOIN message_deliveries d ON d.message_id=m.id AND d.recipient='human:ben' "
                "WHERE m.sender_id='bot:ops' AND m.conversation_id IN (?,?) ORDER BY m.seq",
                (ops, branch),
            )
        ]
        assert len(replies) == 9, replies
        mark = c.execute("SELECT seq FROM messages WHERE id=?", (replies[1],)).fetchone()[0]
        c.execute("UPDATE thread_followers SET last_read_seq=? WHERE thread_id=? AND actor='human:ben'", (mark, ops))
        c.execute("UPDATE messages SET restricted=1 WHERE id IN (?,?)", (replies[2], replies[-2]))
        c.execute("UPDATE messages SET legacy_audience='[\"bot:ops\"]' WHERE id=?", (replies[3],))
        c.execute("UPDATE message_deliveries SET thread_id=NULL WHERE message_id=?", (replies[4],))
        c.execute("UPDATE message_deliveries SET thread_id=? WHERE message_id=?", (branch, replies[5]))
        c.execute("UPDATE messages SET conversation_id=? WHERE id=?", (ops, replies[-1]))
    with api.app.state.store.read_transaction() as c:
        roots = [r[0] for r in c.execute("SELECT id FROM conversations WHERE parent_id IS NULL")]
        for actor in READERS:
            v = threads.actor_viewer(c, actor)
            old_sql, args = old_subtree_unread_sql(c, v, roots)
            assert threads._subtree_unread_sql(c, v, roots) == (old_sql, args), actor  # a few deliveries: walked
            v._many_deliveries = True
            new_sql, _ = threads._subtree_unread_sql(c, v, roots)
            got = sorted(tuple(r) for r in c.execute(new_sql, args))
            assert got == sorted(tuple(r) for r in c.execute(old_sql, args)), actor
            if actor == "human:ben":
                found = {r[3]: r[1] for r in got}
                assert not {replies[0], replies[1]} & set(found), found  # read
                assert {found.get(m) for m in replies[2:6]} == {ops} and found.get(replies[-1]) == ops, found
            bots = [row[3] for row in c.execute("EXPLAIN QUERY PLAN " + new_sql.split(" UNION ALL ")[1], args)]
            assert re.fullmatch(r"SEARCH s USING INDEX \w+ \(root_id=\?\)", bots[0]), bots
            assert any(
                re.fullmatch(r"SEARCH m USING INDEX messages_thread_seq \(conversation_id=\? AND seq>\?\)", p)
                for p in bots
            ), bots
            assert any(
                re.fullmatch(
                    r"SEARCH d USING (COVERING )?INDEX \w+ \((message_id=\? AND recipient=\?|recipient=\? AND message_id=\?)\)",
                    p,
                )
                for p in bots
            ), bots
    monkeypatch.setattr(threads, "MANY_DELIVERIES", 0)
    paths = ("threads/rail", "threads/catch-up", "threads/browse")
    new = {(p, t): _pages(api, t, p) for p in paths for t in READERS.values()}
    monkeypatch.setattr(threads, "_subtree_unread_sql", old_subtree_unread_sql)
    for (path, token), pages in new.items():
        assert _pages(api, token, path) == pages, f"{path} changed for {token}"
    first = new[("threads/rail", "ben-test")][0]
    assert any(r["id"] == ops for r in first["unread"]), first
