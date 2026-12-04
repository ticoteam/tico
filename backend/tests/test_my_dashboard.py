"""The reader's own cards (backend/cards.py): My tasks, Unread threads, Needs you and Updates, pinned to an agent's
sidebar, show each reader only their own and only what they may already read.

Ana owns the company, Ben is an admin, Cara is a member (the base fixture)."""

from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend.tests.helpers.api import post
from backend.tests.helpers.cards import place, task

OWN = ("my_tasks", "unread_threads", "needs_attention", "updates")


def own_cards(api, token="ana-test", data=False):
    """The reader's own cards on the ops bot's sidebar (pinned there by Ana the first time)."""
    with api.app.state.store.read() as c:
        pinned = c.execute("SELECT 1 FROM pins WHERE place='bot:ops'").fetchone()
    if not pinned:
        for template in OWN:
            post(api, "cards", {"template": template, "place": "bot:ops"})
    return {
        p["card"]["template"]: p["card"]["data"] if data else p["card"] for p in place(api, "bot:ops", token)["pins"]
    }


def test_its_cards_show_each_reader_only_their_own(api):
    task(api, "human:cara", "Cara's report", due_at="2026-11-03")
    task(api, "human:ana", "Ana's private thing", private=True)
    task(api, "bot:inbox", "Inbox work")  # Ana's bot: not Cara's to read
    cards = own_cards(api, "cara-test")
    assert [t["title"] for t in cards["my_tasks"]["data"]["tasks"]] == ["Cara's report"]
    assert cards["my_tasks"]["data"]["count"] == 1
    # Her own task's thread may be unread for her; Ana's private task and Ana's bot's work never show.
    assert {t["title"] for t in cards["unread_threads"]["data"]["threads"]} <= {"Cara's report"}
    assert cards["needs_attention"]["data"]["count"] >= 0
    assert set(cards["updates"]["data"]) == {"unread", "updates"}
    ana = own_cards(api)
    assert "Ana's private thing" in [t["title"] for t in ana["my_tasks"]["data"]["tasks"]]
    assert "Cara's report" not in [t["title"] for t in ana["my_tasks"]["data"]["tasks"]]


def test_unread_threads_reads_cores_sidebar_and_only_what_is_unread(api, monkeypatch):
    """The card reads `threads.sidebar` (docs/dev/threads-contract.md §10), which lists only readable threads. Another
    bot's post is activity, not unread."""
    from backend import threads

    seen = []

    def sidebar(c, viewer, cursor=None, limit=50):
        seen.append(viewer.actor)
        me = lambda unread, activity=False: {"unread": unread, "activity": activity}  # noqa: E731
        return {
            "attention": [
                {"id": "th-a", "title": "Launch", "last_seq": 9, "last_message_at": "2026-11-01T10:00:00Z", "me": me(2)}
            ],
            "threads": [
                {"id": "th-a", "title": "Launch", "last_seq": 9, "me": me(2)},
                {"id": "th-b", "title": "Pricing", "last_seq": 12, "me": me(0, True)},
                {"id": "th-c", "title": "Read already", "last_seq": 3, "me": me(0)},
            ],
            "dms": [{"id": "dm-1", "title": "Ana", "last_seq": 5, "me": me(1)}],
            "next_cursor": None,
        }

    monkeypatch.setattr(threads, "sidebar", sidebar)
    own_cards(api)
    seen.clear()
    data = own_cards(api, "cara-test")["unread_threads"]["data"]
    assert [t["id"] for t in data["threads"]] == ["th-a", "dm-1"]  # newest first; th-b is activity only
    assert data["count"] == 2 and data["threads"][0]["unread"] == 2
    assert seen == ["human:cara"]


def test_a_sidebar_builds_thread_attention_once_for_both_cards_and_rechecks_on_the_next_read(api, monkeypatch):
    from backend import thread_attention
    from backend.tests.helpers.thread_attention import members_thread, say

    tid = members_thread(api)
    mention = say(api, tid, "@ana please check.")
    say(api, tid, "Which lease?")  # a second message from Cara that names no one: unread for Ana, never needs-you
    calls, build = [], thread_attention._items

    def counted(c, viewer):
        calls.append(viewer.actor)
        return build(c, viewer)

    own_cards(api)
    monkeypatch.setattr(thread_attention, "_items", counted)
    cards = own_cards(api, data=True)
    assert calls == ["human:ana"]
    # An @ is not on Needs you (#4762); the sidebar's projection still sees the thread.
    assert mention["id"] not in {it["id"] for it in cards["needs_attention"]["items"]}
    assert [it["id"] for it in cards["unread_threads"]["threads"]] == [tid]
    reply = say(api, tid, "Checked.", actor="human:ana")
    calls.clear()
    cards = own_cards(api, data=True)
    assert calls == ["human:ana"]
    assert mention["id"] not in {it["id"] for it in cards["needs_attention"]["items"]}
    # Replying clears attention but preserves the read mark; only an explicit read clears these two human messages.
    assert [(it["id"], it["unread"]) for it in cards["unread_threads"]["threads"]] == [(tid, 2)]
    post(api, f"threads/{tid}/read", {"seq": reply["seq"]})
    calls.clear()
    cards = own_cards(api, data=True)
    assert calls == ["human:ana"]
    assert cards["unread_threads"]["threads"] == []


def test_needs_attention_rows_lead_with_the_task_title(api):
    # Two tasks of Cara's ask the same thing of her: each row reads its own task's title, with the ask as its line.
    from backend.tests.helpers.engine import ok_ask

    for title in ("Fix the invoice export", "Ship the pricing page"):
        tid = task(api, "human:cara", title)
        with api.app.state.store.transaction() as c:
            ok_ask(c, tid, "human:ana", "human:cara", "OK it?")
    task(api, "human:cara", "Book the venue")  # hers, with nothing asked: in Tasks, not here
    cards = own_cards(api, "cara-test", data=True)
    rows = [it for it in cards["needs_attention"]["items"] if it["kind"] == "ask"]
    assert sorted(it["title"] for it in rows) == ["Fix the invoice export", "Ship the pricing page"]
    assert all(it["line"] and it["line"] != it["title"] and it["act"] == "ok" for it in rows), rows
    assert not [it for it in cards["needs_attention"]["items"] if it.get("title") == "Book the venue"]
    assert len({it["line"] for it in rows}) == 1  # the same ask, two different rows


def test_needs_brief_titles_by_task_and_words_what_is_needed():
    from backend.cards import needs_brief

    def item(kind, line, title="Send an email", **more):
        return {"id": kind + line, "kind": kind, "line": line, "task_id": "t1", "task": {"title": title, **more}}

    items = [
        item("ask", "Send this email?") | {"ask": {"kind": "ok"}},
        item("question", "Which date works?", "Pick a launch date"),
        item("task", "Stuck in Build: Ben can't see this task", "Shared one", turn={"share": ["human:ben"]}),
        item("paused", "Connect Google", "Sync the calendar"),
        {"id": "q2", "kind": "question", "line": "Which room?", "task_id": None, "task": None},
    ]
    rows = needs_brief(items, len(items))
    assert [(r["title"], r["act"]) for r in rows] == [
        ("Send an email", "ok"),
        ("Pick a launch date", "reply"),  # a bot's ❓: answered in the chat
        ("Shared one", "fix"),  # a task item is one to let someone see: never "done"
        ("Connect Google", "fix"),  # a Paused cause is not about one task: its own line
        ("Which room?", "reply"),  # a ❓ outside a task: its own line
    ]
    assert [r["line"] for r in rows] == [it["line"] for it in items]
