"""The Inbox's Threads lane (backend/inbox_threads.py) reads a bot and a person alike: an open @ of the person or a
reply to them, on a task's own thread too, and an unread DM each list their root, and none of it is a Needs-you wait
(C28). A crowd of bots cannot bury the person's threads: roots bots alone raised are capped per bot and in all, while
a root a person raised, a pinned one and every thread's history stay. The threads sidebar's first group reads the same
rule. Fictional people only: ana (the person read), ben (owner of the task), cara (the thread's maker), finance and ops
(bots)."""

from backend import hubdb as H
from backend import inbox_threads as IT
from backend import threads
from backend.auth import Identity
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend.tests.helpers.api import get, put, setup_attempt
from backend.tests.helpers.thread_seed import members_thread, say


def lane(api, token="ana-test"):
    """The Threads lane as GET /api/v2/inbox?lane=threads serves it: ({root id: item}, partial)."""
    body = get(api, "inbox?lane=threads", token=token)
    return {i["thread_id"]: i for i in body["items"] if i["lane"] == "threads"}, body["partial_coverage"]


def needs_you_messages(api, token="ana-test"):
    """Needs you's items that stand for a message (a ❓ aside): an @ is never one."""
    items = get(api, "needs-you", token=token)["items"]
    return [i["id"] for i in items if i.get("message_id") and i["kind"] != "question"]


def task_thread(api):
    """Ben's task that Ana asked for; its own thread has the two of them in it."""
    with api.app.state.store.transaction() as c:
        made = H.task_create(
            c, "human:ben", "Budget review", "Details.", "human:ben", requester_actor="human:ana", lint=False
        )
    return made["conversation_id"]


def ana_viewer(api):
    return threads.viewer(api.app.state.auth, Identity("human:ana", "owner", "ana@acme.example"))


def sidebar_attention(api, token="ana-test"):
    return {t["id"]: t for t in get(api, "threads", token=token)["attention"]}


def test_a_bots_at_and_reply_list_their_root_as_a_persons_do_and_neither_is_a_wait(api):
    setup_attempt(api, "finance")
    person_here = members_thread(api, title="Lease")
    say(api, person_here, "@ana can you look at the lease?")
    bot_here = members_thread(api, title="Numbers")
    say(api, bot_here, "@ana the numbers are ready.", actor="bot:finance")
    on_task = task_thread(api)
    with api.app.state.store.transaction() as c:
        threads.post(c, "bot:finance", on_task, "@ana the budget total needs your check.")
    replied = members_thread(api, title="Signed")
    asked = say(api, replied, "Lease: sign it?", actor="human:ana")
    say(api, replied, "Signed copy filed.", actor="bot:finance", in_reply_to=asked["id"])

    # None of these is an open @ of ana: answered (unread until read, never a wait), made moot by an edit, closed.
    answered = members_thread(api, title="Answered")
    say(api, answered, "@ana the rent?", actor="bot:finance")
    say(api, answered, "Paid.", actor="human:ana")
    edited = say(api, members_thread(api, title="Edited"), "@ana wait for the final figure.", actor="bot:finance")
    closed = say(api, members_thread(api, title="Closed"), "@ana the old one.", actor="bot:finance")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE message_deliveries SET state='moot' WHERE message_id=?", (edited["id"],))
        c.execute("UPDATE conversations SET closed_at=? WHERE id=?", (H.now(), closed["conversation_id"]))

    listed, _ = lane(api)
    for root in (person_here, bot_here, on_task, replied):
        assert listed[root]["mention"] is True, root
    assert listed[bot_here]["sender"] == "bot:finance" and listed[person_here]["sender"] == "human:cara"
    assert edited["conversation_id"] not in listed and closed["conversation_id"] not in listed
    assert needs_you_messages(api) == [] and get(api, "needs-you?count=true", token="ana-test")["count"] == 0
    attention = sidebar_attention(api)
    assert {person_here, bot_here, replied, on_task} <= set(attention) and answered not in attention
    assert attention[bot_here]["mentioned"] is True and attention[on_task]["mentioned"] is True
    say(api, bot_here, "On it.", actor="human:ana")
    assert bot_here not in sidebar_attention(api)


def test_an_unread_one_to_one_dm_lists_whether_a_bot_or_a_person_wrote_it(api):
    setup_attempt(api, "finance")
    with api.app.state.store.transaction() as c:
        with_bot = threads.dm(c, "human:ana", ["bot:finance"], title="Finance")["id"]
        with_person = threads.dm(c, "human:cara", ["human:ana"], title="Lease")["id"]
        muted = threads.dm(c, "human:ana", ["bot:ops"], title="Ops")["id"]
    say(api, with_bot, "Numbers are in.", actor="bot:finance")
    say(api, with_person, "Call me when you can.")
    say(api, muted, "Deploy is done.", actor="bot:ops")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE thread_followers SET notify='muted' WHERE thread_id=? AND actor='human:ana'", (muted,))

    listed, _ = lane(api)
    assert listed[with_bot]["sender"] == "bot:finance" and listed[with_bot]["direct"] is True
    assert listed[with_person]["sender"] == "human:cara"
    assert muted not in listed  # a muted thread shows only for an @
    # The sidebar keeps a DM with one bot on its row in Team, not in its first group.
    assert with_bot not in sidebar_attention(api) and with_person in sidebar_attention(api)
    with api.app.state.store.transaction() as c:
        threads.mark_all_read(c, ana_viewer(api), with_bot)
    assert with_bot not in lane(api)[0]


def test_roots_bots_alone_raised_are_capped_per_bot_and_in_all_and_the_rest_stay_readable(api, monkeypatch):
    monkeypatch.setattr(IT, "BOT_ROOTS_EACH", 2)
    monkeypatch.setattr(IT, "BOT_ROOTS", 3)
    setup_attempt(api, "finance")
    setup_attempt(api, "ops")
    by_bot = {"bot:finance": [], "bot:ops": []}
    for bot, n in (("bot:finance", 4), ("bot:ops", 3)):
        for k in range(n):
            root = members_thread(api, title=f"{bot} {k}")
            say(api, root, f"@ana item {k} is ready.", actor=bot)
            by_bot[bot].append(root)
    person = members_thread(api, title="From Cara")
    say(api, person, "@ana a word on the lease?")
    mixed = members_thread(api, title="Mixed")
    say(api, mixed, "Which lease is this?")  # a person's message, new to ana
    say(api, mixed, "@ana the signed one.", actor="bot:ops")

    listed, partial = lane(api)
    assert person in listed and mixed in listed, "a root a person raised is never capped"
    shown = {bot: [r for r in roots if r in listed] for bot, roots in by_bot.items()}
    assert all(len(roots) <= 2 for roots in shown.values()), shown
    assert sum(len(roots) for roots in shown.values()) == 3
    assert partial is False and get(api, "inbox/count", token="ana-test")["capped"] is False, "a rule, not a cut read"

    left_out = next(r for r in by_bot["bot:finance"] if r not in listed)
    put(api, "inbox/marks", {"item_ref": "thread:" + left_out, "pinned": True}, token="ana-test")
    assert left_out in lane(api)[0], "a pinned root is always listed"
    # Every root, listed or not, stays unread and readable in Catch up.
    caught = {i["thread"]["id"] for i in get(api, "threads/catch-up?limit=50", token="ana-test")["items"]}
    assert set(by_bot["bot:finance"]) | set(by_bot["bot:ops"]) <= caught


def test_the_sidebar_attention_takes_the_same_statements_however_many_threads_name_the_person(api, monkeypatch):
    from backend.tests.helpers.health_queries import counted

    def mention_in(n):
        for k in range(n):
            say(
                api,
                members_thread(api, members=("human:ana", "human:ben"), title=f"Plan {k}"),
                f"@ana can you check {k}?",
            )

    mention_in(2)
    _, few = counted(api, monkeypatch, "/api/v2/threads?limit=50")
    mention_in(20)
    _, many = counted(api, monkeypatch, "/api/v2/threads?limit=50")
    assert many - few <= 2, (few, many)


def test_a_mention_of_a_dotted_id_names_only_that_person_and_a_trailing_full_stop_still_names_the_first(api):
    """The @ list writes a person's id, so @ana.lee must not also @ ana (on a private task it would widen who reads)."""
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO humans (id, name, email, slack_id, teams) VALUES (?,?,?,?,?)",
            ("ana.lee", "Ana Lee", "ana.lee@acme.example", None, "[]"),
        )
        assert threads.mentions(c, None, "@ana.lee can you check?") == [("human:ana.lee", "mention")]
        assert threads.mentions(c, None, "Ask @ana.") == [("human:ana", "mention")]
        assert threads.names(c, "human:ana", "cc @ana.lee") is False
