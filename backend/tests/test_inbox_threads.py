"""The Inbox's Threads lane (backend/inbox_threads.py) reads a bot and a person alike: an open @ of the person or a
reply to them, on a task's own thread too, and an unread DM each list their root, and none of it is a Needs-you wait
(C28). A crowd of bots cannot bury the person's threads: roots bots alone raised are capped per bot and in all, while
a root a person raised, a pinned one and every thread's history stay. The threads sidebar's first group reads the same
rule. Fictional people only: ana (the person read), ben (owner of the task), cara (the thread's maker), finance and ops
(bots)."""

from datetime import datetime, timedelta, timezone
import json

from backend import hubdb as H
from backend import inbox
from backend import inbox_cache
from backend import inbox_threads as IT
from backend import thread_rail as R
from backend import threads
from backend.auth import Identity
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend.tests.helpers.api import get, post, put, setup_attempt, unrelated_task_managers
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


def bot_at(api, bot="bot:finance", title="Numbers", to="ana"):
    root = members_thread(api, members=("human:" + to,), title=title)
    say(api, root, f"@{to} {title} is ready.", actor=bot)
    return root


def version(api, root):
    with api.app.state.store.read() as c:
        return IT.versions(c, [root])[root]


def test_bot_ats_however_many_never_hide_an_older_root_a_person_raised_or_pinned(api, monkeypatch):
    monkeypatch.setattr(R, "CATCH_UP_SHOWN", 4)  # the walk's stop, at 99 in use: four bot @s stand for ninety-nine
    setup_attempt(api, "finance")
    setup_attempt(api, "ops")
    person = members_thread(api, title="From Cara")
    say(api, person, "@ana a word on the lease?")
    pinned = bot_at(api, "bot:ops", "Pinned")
    put(api, "inbox/marks", {"item_ref": "thread:" + pinned, "pinned": True}, token="ana-test")
    newer = [bot_at(api, title=f"Bot {k}") for k in range(4)]

    listed, partial = lane(api)
    assert person in listed and pinned in listed
    assert set(newer) <= set(listed) and partial is False


def test_a_bots_ats_in_sub_threads_under_read_messages_of_a_person_are_the_bots_and_capped(api):
    setup_attempt(api, "finance")
    roots = []
    for k in range(IT.BOT_ROOTS_EACH + 1):
        root = members_thread(api, title=f"Plan {k}")
        topic = say(api, root, f"Plan {k} is up.")  # a person's, which ana reads before the bot writes under it
        with api.app.state.store.transaction() as c:
            threads.mark_all_read(c, ana_viewer(api), root)
            sub = threads.sub_thread(c, "human:cara", topic["id"])["id"]
        say(api, sub, f"@ana plan {k} has a gap.", actor="bot:finance")
        roots.append(root)

    listed, _ = lane(api)
    assert len([r for r in roots if r in listed]) == IT.BOT_ROOTS_EACH


def test_done_snoozed_and_hidden_roots_take_no_place_of_the_bot_cap_in_the_list_or_the_count(api, monkeypatch):
    monkeypatch.setattr(IT, "BOT_ROOTS_EACH", 2)
    setup_attempt(api, "finance")
    older, newer = bot_at(api, title="Oldest"), bot_at(api, title="Older")
    hidden, snoozed, done = bot_at(api, title="Hidden"), bot_at(api, title="Snoozed"), bot_at(api, title="Done")
    on_task = task_thread(api)
    with api.app.state.store.transaction() as c:
        threads.post(c, "bot:finance", on_task, "@ana the budget total needs your check.")
    for root, state in ((done, {"state": "done"}), (on_task, {"state": "done"})):
        put(
            api,
            "inbox/marks",
            {"item_ref": "thread:" + root, **state, "expected_version": version(api, root)},
            token="ana-test",
        )
    until = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    put(
        api,
        "inbox/marks",
        {
            "item_ref": "thread:" + snoozed,
            "state": "snoozed",
            "until": until,
            "expected_version": version(api, snoozed),
        },
        token="ana-test",
    )
    put(api, "inbox/rules", {"rules": "Hide the hidden one."}, token="ana-test")
    hide = {"thread:" + hidden: inbox_cache.Verdict(priority=0.0, needs_me=0.0, hide=0.95)}
    monkeypatch.setattr(inbox_cache, "engine_for", lambda *a, **k: object())
    monkeypatch.setattr(inbox_cache, "rank", lambda *a, **k: inbox_cache.Ranking(hide, "rules", False))

    def section(name):
        body = get(api, f"inbox?lane=threads&section={name}", token="ana-test")
        return {i["thread_id"] for i in body["items"]}, body["counts"]

    main, counts = section("main")
    assert main == {older, newer}
    assert section("hidden")[0] == {hidden} and section("snoozed")[0] == {snoozed}
    count = get(api, "inbox/count", token="ana-test")
    assert counts["main"] == count["lanes"]["threads"] == 2


def test_a_count_checks_no_message_of_a_root_that_is_done_or_a_finished_tasks(api, monkeypatch):
    """A Done mark at the root's present version, or a finished task, takes a root out whatever is in it, so none of its
    messages is checked. A message after the Done mark, a person's @ after the finish or a pin still lists it."""
    store = api.app.state.store

    def mark(root, **state):
        put(api, "inbox/marks", {"item_ref": "thread:" + root, **state}, token="ana-test")

    done, reopened, waiting = (members_thread(api, title=title) for title in ("Done", "Reopened", "Waiting"))
    for root in (done, reopened, waiting):
        say(api, root, "@ana a word on the lease?")
    for root in (done, reopened):
        mark(root, state="done", expected_version=version(api, root))
    say(api, reopened, "One more thing on the lease.")

    rooms = {}
    for title in ("finished", "asked", "pinned"):
        with store.transaction() as c:
            made = H.task_create(
                c, "human:ben", title, "Details.", "human:ben", requester_actor="human:ana", lint=False
            )
            threads.post(c, "human:ben", made["conversation_id"], "@ana before the finish")
            H.task_done(c, "human:ben", made["id"], "Done.", seen_version=H.task(c, made["id"])["version"])
        rooms[title] = made["conversation_id"]
    say(api, rooms["asked"], "@ana after the finish", actor="human:ben")
    mark(rooms["pinned"], pinned=True)

    checked, by_rows, one = set(), R._readable_ids, threads.message_readable
    monkeypatch.setattr(
        R, "_readable_ids", lambda c, v, light: checked.update(m["id"] for m in light) or by_rows(c, v, light)
    )
    monkeypatch.setattr(threads, "message_readable", lambda c, v, m, **k: checked.add(m["id"]) or one(c, v, m, **k))
    count = get(api, "inbox/count", token="ana-test")
    with store.read() as c:
        roots = {
            r[0]
            for r in c.execute(
                "SELECT COALESCE(s.root_id, s.id) FROM messages m JOIN conversations s ON s.id=m.conversation_id "
                "WHERE m.id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(checked)),),
            )
        }
    listed, _ = lane(api)
    assert {reopened, waiting, rooms["asked"], rooms["pinned"]} == set(listed)
    assert count["lanes"]["threads"] == len(listed)
    assert waiting in roots and not roots & {done, rooms["finished"]}


def test_finished_tasks_take_no_place_of_the_walks_scan(api, monkeypatch):
    """The walk looks at CATCH_UP_SCAN roots: ones the Inbox leaves out never push an older root past it."""
    monkeypatch.setattr(R, "CATCH_UP_SCAN", 2)
    older = members_thread(api, title="Older")
    say(api, older, "The lease is filed.", to_actor="human:ana")
    with api.app.state.store.transaction() as c:
        for k in range(3):
            made = H.task_create(
                c, "human:ben", f"Task {k}", "Details.", "human:ben", requester_actor="human:ana", lint=False
            )
            H.task_done(c, "human:ben", made["id"], "Done.", seen_version=H.task(c, made["id"])["version"])
            threads.post(c, "human:ben", made["conversation_id"], "A word after the finish", to_actor="human:ana")
    assert older in lane(api)[0]


def test_a_root_whose_newest_message_is_a_notice_of_tico_or_an_agent_is_never_raised_unless_it_ats_them(api):
    """A "Started task" notice in a chat with an agent, or an agent's Update, is read on its thread: the root leaves the
    Inbox, its list and its count, until someone writes in it again. A root that @s the person stays."""
    setup_attempt(api, "finance")
    with api.app.state.store.transaction() as c:
        chat = threads.dm(c, "human:ana", ["bot:finance"], title="Finance")["id"]
    say(api, chat, "Numbers are in.", actor="bot:finance")
    at = bot_at(api, title="Numbers")
    assert {chat, at} <= set(lane(api)[0])

    def notice(root, actor, text, refs):
        with api.app.state.store.transaction() as c:
            H._write_message(c, actor, "human:ana", text, threads.thread_row(c, root), "notice", refs, None, None)

    started = {"task": "t1", "task_started": True, "quiet": True}
    notice(chat, H.TICO_ACTOR, "Started task: Weekly review", started)
    notice(at, H.TICO_ACTOR, "Started task: Weekly review", started)
    listed = lane(api)[0]
    assert chat not in listed and at in listed
    assert get(api, "inbox/count", token="ana-test")["lanes"]["threads"] == len(listed)
    say(api, chat, "One more thing.", actor="bot:finance")
    assert chat in lane(api)[0]
    notice(chat, "bot:finance", "Update, 2026-12-18", {"card": "update", "quiet": True})
    assert chat not in lane(api)[0]


def test_roots_past_the_bot_cap_are_asked_too_so_the_ones_a_hide_lets_in_have_their_own_answers(api, monkeypatch):
    """Decide hides the two newest of a bot's roots, which lets the two past the cap into main: they were asked about
    with the rest, so the one Decide hides stays hidden (it was never asked, and so sat in main unscored, before)."""
    from clients import judge as J
    from backend import decide_groups as DG
    from backend import judge

    asked, hidden = [], {"Newest", "Newer", "Oldest"}

    def fake(state, questions, label=None):
        parts = DG.split(state, questions) or [("item1", state, {q: q for q in questions})]
        answers = {}
        for _name, one, mine in parts:
            asked.append(one["item"]["title"])
            hide = one["item"]["title"] in hidden
            answers[mine["priority"]] = {"score": 0.0 if hide else 3.0, "confidence": 0.9}
            answers[mine["needs_me"]] = {"noul": 0.1 if hide else 0.9}
            answers[mine["hide"]] = {"noul": 0.95 if hide else 0.05}
        return {"model": J.GATEWAY_MODEL, "provider": J.GATEWAY_PROVIDER, "usage": {}, "ms": 5, "answers": answers}

    fake.model, fake.provider = J.GATEWAY_MODEL, J.GATEWAY_PROVIDER
    monkeypatch.setattr(IT, "BOT_ROOTS_EACH", 2)
    setup_attempt(api, "finance")
    oldest, older = bot_at(api, title="Oldest"), bot_at(api, title="Older")
    newer, newest = bot_at(api, title="Newer"), bot_at(api, title="Newest")
    assert set(lane(api)[0]) == {newer, newest}
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: fake)
    inbox_cache.CACHE.clear()
    try:
        put(api, "inbox/rules", {"rules": "Hide what I name."}, token="ana-test")
        lane(api)
        assert inbox_cache.idle(10)
        assert {"Oldest", "Older"} <= set(asked), asked
        shown, _ = lane(api)
        assert set(shown) == {older}, "the root past the cap has its own answer: hidden"
        hidden = get(api, "inbox?lane=threads&section=hidden", token="ana-test")["items"]
        assert {i["thread_id"] for i in hidden} == {oldest, newer, newest}
    finally:
        assert inbox_cache.idle(10)
        inbox_cache.CACHE.clear()


def test_an_unread_message_of_a_person_the_reader_may_not_read_never_lifts_the_bot_cap(api, monkeypatch):
    monkeypatch.setattr(IT, "BOT_ROOTS_EACH", 1)
    setup_attempt(api, "finance")
    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
        secret = H.task_create(c, "human:cara", "Private plan", "Details.", "human:cara", private=True, lint=False)[
            "id"
        ]
    plain = bot_at(api, title="Plain", to="ben")
    hiding = members_thread(api, members=("human:ben",), title="Hiding")
    say(api, hiding, "Private numbers", refs={"task": secret})
    say(api, hiding, "@ben Hiding is ready.", actor="bot:finance")

    listed, _ = lane(api, token="ben-test")
    assert hiding in listed and plain not in listed
    assert "Private" not in str(listed)


def test_a_root_with_many_new_messages_is_settled_by_its_newest_readable_one(api):
    """What raises a root, and whether it names the reader, each need one message they may read: the rest of a busy
    root's are not checked, and messages they may not read still never stand for the older one they may."""
    setup_attempt(api, "finance")
    setup_attempt(api, "ops")
    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
        made = H.task_create(c, "human:cara", "Private plan", "Details.", "human:cara", private=True, lint=False)
    roots = {}
    for title, sender in (("Bot", "bot:finance"), ("Person", "human:cara")):
        roots[title] = members_thread(api, members=("human:ben",), title=title)
        for k in range(8):
            say(api, roots[title], f"@ben {title} number {k}.", actor=sender)
    say(api, roots["Person"], "@ben the bot's newer word.", actor="bot:finance")
    hiding = members_thread(api, members=("human:ben",), title="Hiding")
    shown = say(api, hiding, "@ben Hiding is ready.", actor="bot:ops")
    hidden = [say(api, hiding, f"@ben private {k}", refs={"task": made["id"]})["id"] for k in range(6)]
    secret = members_thread(api, members=("human:ben",), title="All private")
    say(api, secret, "@ben private", refs={"task": made["id"]})

    with api.app.state.store.read_transaction() as c:
        ben = threads.actor_viewer(c, "human:ben")
        raising, naming, known = {}, {}, {}
        bots, people = IT._raisers(c, ben, [*roots.values(), hiding, secret], {}, raising)
        named = R._mentioned(c, ben, naming)
        assert R._mentioned(c, ben, known, {roots["Bot"]: []}) == named - {roots["Bot"]}
        rows = c.execute(
            "SELECT id, conversation_id FROM messages WHERE conversation_id IN (?, ?)", tuple(roots.values())
        ).fetchall()
    assert {rid: bot for rid, (bot, _at) in bots.items()} == {roots["Bot"]: "bot:finance", hiding: "bot:ops"}
    assert bots[hiding][1] == shown["created_at"]
    assert people == {roots["Person"]}
    assert named == {*roots.values(), hiding}
    assert not any(raising[mid] for mid in hidden)
    busy = {r["id"]: r["conversation_id"] for r in rows}
    for seen in (raising, naming):
        assert sorted(busy[mid] for mid in seen if mid in busy) == sorted(roots.values()), "one check a busy root"
    assert roots["Bot"] not in {busy.get(mid) for mid in known}


def test_a_bots_newer_dm_takes_its_place_before_its_older_ats(api, monkeypatch):
    monkeypatch.setattr(IT, "BOT_ROOTS_EACH", 2)
    setup_attempt(api, "finance")
    ats = [bot_at(api, title=f"At {k}") for k in range(2)]
    with api.app.state.store.transaction() as c:
        dm = threads.dm(c, "human:ana", ["bot:finance"], title="Finance")["id"]
    say(api, dm, "Numbers are in.", actor="bot:finance")

    listed, _ = lane(api)
    assert dm in listed and ats[1] in listed and ats[0] not in listed


def test_one_busy_thread_of_ats_never_pushes_another_open_at_out_of_the_sidebar(api, monkeypatch):
    monkeypatch.setattr(R, "ATTENTION_SCAN", 2)  # roots read, at 500 in use: three @s in one root stand for 501
    older = members_thread(api, title="Older")
    say(api, older, "@ana the lease?")
    busy = members_thread(api, title="Busy")
    for k in range(3):
        say(api, busy, f"@ana number {k}?")

    attention = sidebar_attention(api)
    assert attention[older]["mentioned"] is True and attention[busy]["mentioned"] is True


def test_a_message_only_written_to_the_person_is_unread_until_read_and_never_an_open_at(api):
    fyi = members_thread(api, title="FYI")
    say(api, fyi, "The lease is filed.", to_actor="human:ana")

    listed, _ = lane(api)
    assert listed[fyi]["mention"] is False and fyi not in sidebar_attention(api)
    with api.app.state.store.transaction() as c:
        threads.mark_all_read(c, ana_viewer(api), fyi)
    assert fyi not in lane(api)[0] and fyi not in sidebar_attention(api)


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


def test_finished_pipeline_tasks_stay_quiet_while_opt_in_and_plain_done_surface_in_inbox(api):
    """Pipeline and routine tasks ending Done write a quiet Done line in the thread and stay out of Inbox (even with
    an old @mention or follow), Closed tasks ALWAYS stay out of Inbox (even if bot-closed or opted-in), while
    (a) opted-in readers (including non-requesters) and (b) plain direct tasks ending Done surface their Done line in
    Inbox and clear once marked read."""
    setup_attempt(api, "finance")
    now = H.now()

    def follow(c, root):
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
            "VALUES (?,?,?,1,'live','manual',?,?)",
            (f"f-{root}", root, "human:ana", now, now),
        )

    # Create a board pipeline ("ship") with one work stage owned by bot:finance.
    post(
        api,
        "pipelines/ship",
        {
            "name": "Ship",
            "prefix": "S",
            "stages": [
                {"id": "build", "name": "Build", "owner": "bot:finance", "requirements": [{"kind": "owner_done"}]}
            ],
        },
        token="ana-test",
    )

    with api.app.state.store.transaction() as c:
        # AC-1 & AC-7: Pipeline task ends Done -> Done line written quietly, excluded from Inbox even with follow/mention.
        pipe_done = H.task_create(
            c, "human:ana", "Pipeline shipped", "Details.", "bot:finance", pipeline="ship", lint=False
        )
        pipe_done_root = pipe_done["conversation_id"]
        follow(c, pipe_done_root)
        H.task_done(c, "bot:finance", pipe_done["id"], "Merged PR #1.", seen_version=pipe_done["version"])
        threads.post(c, "bot:finance", pipe_done_root, "@ana quick follow-up after done.")

        # AC-2 & non-requester reader: Pipeline task with Ben (non-requester) opted in, Ana (requester) not opted in.
        pipe_optin = H.task_create(
            c, "human:ana", "Pipeline opted in", "Details.", "bot:finance", pipeline="ship", lint=False
        )
        pipe_optin_root = pipe_optin["conversation_id"]
        # Opt Ben in via task_followers before completion.
        from backend import task_followers

        task_followers.set_notify_done(c, pipe_optin["id"], "human:ben", True)
        H.task_done(c, "bot:finance", pipe_optin["id"], "PR #2 live.", seen_version=pipe_optin["version"])

        # AC-3: Plain (general, non-routine) task ends Done -> requester Ana hears it in Inbox.
        plain_done = H.task_create(c, "human:ana", "Research CRMs", "Count CRMs.", "bot:finance", lint=False)
        plain_done_root = plain_done["conversation_id"]
        H.task_done(c, "bot:finance", plain_done["id"], "HubSpot 14, Salesforce 6.", seen_version=plain_done["version"])

        # AC-4: Closed tasks ALWAYS clear out of Inbox (bot-closed, opted-in, pinned, or self-closed).
        bot_closed = H.task_create(
            c, "human:ana", "Migrate Slack links", "Old links.", "bot:finance", pipeline="ship", lint=False
        )
        bot_closed_root = bot_closed["conversation_id"]
        task_followers.set_notify_done(c, bot_closed["id"], "human:ana", True)
        H.task_close(
            c, "bot:finance", bot_closed["id"], "Blocked on missing token.", seen_version=bot_closed["version"]
        )

        self_closed = H.task_create(
            c, "human:ana", "Self closed", "Details.", "bot:finance", pipeline="ship", lint=False
        )
        self_closed_root = self_closed["conversation_id"]
        follow(c, self_closed_root)
        H.task_close(c, "human:ana", self_closed["id"], "No longer needed.", seen_version=self_closed["version"])

        # AC-5: Housekeeping routine task (tasks.routine=1) ends Done -> stays quiet even on general pipeline;
        # a person's own scheduled task with occurrence but routine=0 still notifies the requester.
        routine_done = H.task_create(
            c,
            H.TICO_ACTOR,
            "Nightly sweep",
            "Sweep.",
            "bot:finance",
            requester_actor="human:ana",
            housekeeping=True,
            routine=True,
            lint=False,
        )
        routine_done_root = routine_done["conversation_id"]
        H.task_done(c, "bot:finance", routine_done["id"], "Swept.", seen_version=routine_done["version"])

        person_occ_done = H.task_create(
            c,
            "human:ana",
            "Morning brief",
            "Summarize today.",
            "bot:finance",
            occurrence="auto-1:2026-12-10",
            lint=False,
        )
        person_occ_root = person_occ_done["conversation_id"]
        H.task_done(
            c, "bot:finance", person_occ_done["id"], "Three items today.", seen_version=person_occ_done["version"]
        )

        # Open task stays visible.
        open_task = H.task_create(c, "human:ana", "Open feature", "Details.", "bot:finance", lint=False)
        open_root = open_task["conversation_id"]
        follow(c, open_root)
        threads.post(c, "human:ben", open_root, "Still working on it.")

        # Quiet Done line is still stored in the pipeline task's thread with zero deliveries.
        [quiet_line] = c.execute(
            "SELECT id, body, refs FROM messages WHERE wake_key LIKE ?", (f"{pipe_done['id']}:%:told",)
        ).fetchall()
        assert quiet_line["body"] == "Done: Merged PR #1."
        assert c.execute("SELECT 1 FROM message_deliveries WHERE message_id=?", (quiet_line["id"],)).fetchall() == []

    ana_listed, _ = lane(api, "ana-test")
    assert pipe_done_root not in ana_listed, "pipeline Done stays out of requester's Inbox"
    assert pipe_optin_root not in ana_listed, "pipeline Done stays out of non-opted-in requester's Inbox"
    assert self_closed_root not in ana_listed, "self-closed task stays out of Inbox"
    assert routine_done_root not in ana_listed, "housekeeping routine Done stays out of Inbox"
    assert person_occ_root not in ana_listed, "scheduled task Done stays quiet unless opted in via task_notify_done"
    assert plain_done_root not in ana_listed, "plain direct task Done stays quiet unless opted in via task_notify_done"
    assert bot_closed_root not in ana_listed, "closed task always stays out of Inbox (even bot-closed or opted-in)"
    assert open_root in ana_listed, "open task stays visible"

    ben_listed, _ = lane(api, "ben-test")
    assert pipe_optin_root in ben_listed, "opted-in non-requester reader gets Done notice in Inbox"
    assert ben_listed[pipe_optin_root]["direct"] is False, "opted-in Done notice is not boosted as direct"
    assert pipe_done_root not in ben_listed

    # Marking the delivered Done item read removes it cleanly from Ben's Inbox.
    ver = int(ben_listed[pipe_optin_root]["item_version"])
    put(
        api,
        "inbox/marks",
        {"item_ref": f"thread:{pipe_optin_root}", "read_marks": [{"thread_id": pipe_optin_root, "seq": ver}]},
        token="ben-test",
    )
    ben_after, _ = lane(api, "ben-test")
    assert pipe_optin_root not in ben_after, "marking Done notice read clears it from Inbox"


def test_slack_channels_respect_mentions_all_and_off_while_native_threads_always_appear(api):
    """Active linked Slack channels default to mentions-only, support all/off overrides, and never hide native Tico or
    DM threads."""
    now = H.now()
    with api.app.state.store.transaction() as c:
        ch_quiet = threads.create(c, "human:ana", audience="company", title="#general")["id"]
        ch_mentioned = threads.create(c, "human:ana", audience="company", title="#alerts")["id"]
        native_dm = threads.create(c, "human:ana", audience="members", members=["human:ana", "human:ben"], title="DM")[
            "id"
        ]
        for idx, (tid, cid, name) in enumerate(
            ((ch_quiet, "C000111111", "general"), (ch_mentioned, "C000222222", "alerts")), 1
        ):
            c.execute(
                "INSERT INTO slack_thread_links(id,thread_id,channel_ref,channel_id,channel_name,state,linked_by,"
                "created_at,updated_at) VALUES (?,?,?,?,?,'active','human:ana',?,?)",
                (f"lnk-{idx}", tid, f"#{name}", cid, name, now, now),
            )
            c.execute(
                "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
                "VALUES (?,?,?,1,'live','manual',?,?)",
                (f"fl-{idx}", tid, "human:ana", now, now),
            )
        threads.post(c, "human:ben", ch_quiet, "See you guys tomorrow!")
        threads.post(c, "human:ben", ch_mentioned, "@ana please check production alert")
        threads.post(c, "human:ben", native_dm, "Quick DM question")

    # Default (mentions): quiet channel hidden, mentioned channel + DM shown.
    listed, _ = lane(api)
    assert ch_quiet not in listed
    assert ch_mentioned in listed
    assert native_dm in listed

    # Suspended link is still treated as Slack-backed (does not leak unfiltered).
    with api.app.state.store.transaction() as c:
        ch_susp = threads.create(c, "human:ana", audience="company", title="#paused")["id"]
        c.execute(
            "INSERT INTO slack_thread_links(id,thread_id,channel_ref,channel_id,channel_name,state,linked_by,"
            "created_at,updated_at) VALUES ('lnk-susp',?,'#paused','C000333333','paused','suspended','human:ana',?,?)",
            (ch_susp, now, now),
        )
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
            "VALUES ('fl-susp',?,?,1,'live','manual',?,?)",
            (ch_susp, "human:ana", now, now),
        )
        threads.post(c, "human:ben", ch_susp, "Unmentioned chatter while suspended")
    assert ch_susp not in lane(api)[0]

    # Explicit 'all' includes quiet channel; explicit 'off' hides even mentioned channel; pinned & snoozed survive.
    put(
        api,
        "inbox/sources",
        {"modes": {f"slack:{ch_quiet}": "all", f"slack:{ch_mentioned}": "off"}},
        token="ana-test",
    )
    by_id, _ = lane(api)
    assert ch_quiet in by_id
    assert ch_mentioned not in by_id
    assert native_dm in by_id

    # Pinning a root in an 'off' channel keeps it visible; snoozing a root keeps it reachable in Snoozed.
    put(api, "inbox/marks", {"item_ref": f"thread:{ch_mentioned}", "pinned": True}, token="ana-test")
    assert ch_mentioned in lane(api)[0]
    put(api, "inbox/marks", {"item_ref": f"thread:{ch_mentioned}", "pinned": False}, token="ana-test")
    until = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    put(
        api,
        "inbox/marks",
        {
            "item_ref": f"thread:{ch_quiet}",
            "state": "snoozed",
            "until": until,
            "expected_version": by_id[ch_quiet]["item_version"],
        },
        token="ana-test",
    )
    put(api, "inbox/sources", {"modes": {f"slack:{ch_quiet}": "off"}}, token="ana-test")
    snoozed = get(api, "inbox?section=snoozed", token="ana-test")["items"]
    assert f"thread:{ch_quiet}" in [i["item_ref"] for i in snoozed]


def test_watcher_note_is_skipped_when_picking_preview_line(api):
    """Automated 'Watcher note.' messages do not overwrite the real human/bot preview line."""
    with api.app.state.store.transaction() as c:
        tid = threads.create(c, "human:ana", audience="members", members=["human:ana", "human:ben"], title="QA")["id"]
        threads.post(c, "human:ben", tid, "The QA fix is ready for your review.")
        threads.post(c, "human:ben", tid, "Watcher note. Review Manager watcher detected state ready.")

    listed, _ = lane(api)
    assert listed[tid]["line"] == "The QA fix is ready for your review."


def test_legacy_rule_warning_prefix_is_stripped_from_preview_and_stale_bot_chatter_drops_direct(api):
    """A historical 'Warning: ... may break the rule' prefix is stripped from the Inbox line, and a task thread whose
    newest bot message moved on to bot-to-bot status chatter loses the stale `direct` boost."""
    setup_attempt(api, "finance")
    warn = "Warning: Finance's message may break the rule 'Use plain words.'."
    with api.app.state.store.transaction() as c:
        active = H.task_create(
            c, "human:ben", "Payout release", "Details.", "human:ben", requester_actor="human:ana", lint=False
        )["conversation_id"]
        moved_on = H.task_create(
            c, "human:ben", "Staging build", "Details.", "human:ben", requester_actor="human:ana", lint=False
        )["conversation_id"]
        threads.post(c, "bot:finance", active, f"{warn}\n\n@ana should we release the payout?")
        threads.post(c, "bot:finance", moved_on, "@ana initial question two days ago")
        threads.post(c, "bot:finance", moved_on, "Release Owner: staging build passed, waiting on QA.")

    listed, _ = lane(api)
    assert listed[active]["line"] == "@ana should we release the payout?"
    assert listed[active]["direct"] is True and listed[active]["mention"] is True
    assert listed[moved_on]["mention"] is True and listed[moved_on]["direct"] is False


def test_legacy_participants_on_open_task_thread_do_not_pull_unmentioned_person_into_inbox(api):
    """An open task thread whose legacy `conversations.participants` column includes a person (e.g. from an earlier
    bot reply addressed to them) does not appear in their Inbox when they are not following it, not its owner/member,
    not pinned, and not @mentioned — while an explicit @mention or follow still surfaces it."""
    setup_attempt(api, "finance")
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "bot:finance", "Hotfix release", "Details.", "bot:finance", lint=False)
        root = task["conversation_id"]
        # Simulate legacy participants list carrying human:ana alongside bot:finance, with no follow or membership.
        c.execute(
            "UPDATE conversations SET owner_id=NULL, participants=? WHERE id=?",
            (json.dumps(["bot:finance", "human:ana"]), root),
        )
        c.execute("DELETE FROM thread_followers WHERE thread_id=? AND actor='human:ana'", (root,))
        c.execute("DELETE FROM thread_members WHERE thread_id=? AND actor='human:ana'", (root,))
        threads.post(c, "bot:finance", root, "Waiting for a Go from a person.", to_actor="human:ana")
        threads.post(c, "human:ben", root, "I gave the Go.")
        threads.post(c, "bot:finance", root, "@ben Can you merge master into develop?")

    assert root not in lane(api, "ana-test")[0]

    # An explicit @mention of Ana on that same task thread still surfaces it in her Inbox.
    with api.app.state.store.transaction() as c:
        threads.post(c, "bot:finance", root, "@ana Can you check this hotfix?")
    listed, _ = lane(api, "ana-test")
    assert root in listed and listed[root]["mention"] is True


def test_routine_bot_progress_on_task_thread_stays_out_of_inbox_unless_mentioned_or_owned(api):
    """Routine unmentioned bot status updates on an open task owned by a bot do not wake the requester's Inbox, while
    a human comment, an explicit @mention of the reader, or a task owned by the reader still surfaces."""
    setup_attempt(api, "finance")
    now = H.now()
    with api.app.state.store.transaction() as c:
        bot_task = H.task_create(c, "human:ana", "Build pricing", "Details.", "bot:finance", lint=False)
        bot_root = bot_task["conversation_id"]
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
            "VALUES (?,?,?,1,'live','manual',?,?)",
            (f"f-{bot_root}", bot_root, "human:ana", now, now),
        )
        threads.post(c, "bot:finance", bot_root, "Moved to Human QA. Waiting on sandbox deploy.")

        owned_task = H.task_create(c, "human:ben", "Review pricing", "Details.", "human:ana", lint=False)
        owned_root = owned_task["conversation_id"]
        threads.post(c, "bot:finance", owned_root, "Attached the latest sheet for your review.")

    listed, _ = lane(api, "ana-test")
    assert bot_root not in listed, "unmentioned bot progress on bot-owned task stays out of requester Inbox"
    assert owned_root in listed, "bot note on task owned by reader still appears"

    # An explicit @mention of Ana on the bot-owned task surfaces it immediately.
    with api.app.state.store.transaction() as c:
        threads.post(c, "bot:finance", bot_root, "@ana ready for your approval.")
    assert bot_root in lane(api, "ana-test")[0]


def test_a_persons_at_on_a_task_is_never_crowded_out_by_bots_newer_ats(api, monkeypatch):
    """The open @s on task threads are read of the TASK_MENTIONS roots with the newest: bots' newer @s once filled them
    and a person's older @ on an open task reached neither the Inbox nor the threads sidebar."""
    import functools

    setup_attempt(api, "finance")
    with api.app.state.store.transaction() as c:
        person_task = H.task_create(c, "human:ben", "Merge the fix", "Details.", "human:ben", lint=False)
        person_root = person_task["conversation_id"]
        threads.post(c, "human:ben", person_root, "@ana this must be merged too")
        bot_task = H.task_create(c, "human:ben", "Build pricing", "Details.", "bot:finance", lint=False)
        bot_root = bot_task["conversation_id"]
        threads.post(c, "bot:finance", bot_root, "@ana ready for your approval.")
        threads.mark_all_read(c, ana_viewer(api), person_root)  # read, still open: only the open @ keeps it
    monkeypatch.setattr(IT, "TASK_MENTIONS", 1)
    monkeypatch.setattr(IT, "task_mentions", functools.partial(IT.task_mentions, limit=1))
    listed, partial = lane(api, "ana-test")
    assert bot_root in listed and partial is True
    assert person_root in listed, "a person's @ is never crowded out by bots' newer ones"
    assert person_root in sidebar_attention(api), "nor out of the sidebar's first group"


def test_slack_mentions_channel_marked_done_does_not_reopen_on_unrelated_messages(api):
    """Opening a mentions-mode Slack channel without replying keeps an unanswered @mention in Inbox; marking it Done
    clears handled mentions (surviving inbox_marks.collect across later unrelated chatter), and a new @mention brings
    it right back."""
    from backend import inbox_marks

    now = H.now()
    with api.app.state.store.transaction() as c:
        ch = threads.create(c, "human:ana", audience="company", title="#deploy")["id"]
        c.execute(
            "INSERT INTO slack_thread_links(id,thread_id,channel_ref,channel_id,channel_name,state,linked_by,"
            "created_at,updated_at) VALUES ('lnk-dep',?,'#deploy','C000999999','deploy','active','human:ana',?,?)",
            (ch, now, now),
        )
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
            "VALUES ('fl-dep',?,?,1,'live','manual',?,?)",
            (ch, "human:ana", now, now),
        )
        threads.post(c, "human:ben", ch, "@ana can you check the deploy?")

    listed, _ = lane(api, "ana-test")
    assert ch in listed
    # Simply opening/reading the channel without replying or marking Done keeps the unanswered @mention in Inbox.
    post(api, f"threads/{ch}/read", {"seq": int(listed[ch]["item_version"])}, token="ana-test")
    assert ch in lane(api, "ana-test")[0]

    put(
        api,
        "inbox/marks",
        {"item_ref": f"thread:{ch}", "state": "done", "expected_version": listed[ch]["item_version"]},
        token="ana-test",
    )
    assert ch not in lane(api, "ana-test")[0]

    # Unrelated messages in Slack bump channel activity and collect() runs, yet the mentions-only channel stays clear.
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:ben", ch, "@here Back-end Deploy finished")
        threads.post(c, "human:ben", ch, "Hey @cara can you check staging?")
        inbox_marks.collect(c, "human:ana")
    assert ch not in lane(api, "ana-test")[0]

    # A new direct @mention of Ana brings the channel back into Inbox.
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:ben", ch, "@ana hotfix needs your eyes")
    assert ch in lane(api, "ana-test")[0]


def test_done_task_threads_are_checked_for_a_newer_at_only_when_needed_and_in_one_scan(api, monkeypatch):
    """The scan for an @ past a Done mark is skipped while the marks still hold, and runs once a read however many
    batches need it. Every newer @ the person may read still lists its thread, in the list and the count, and one they
    may not read never does. A pinned thread stays listed throughout."""
    from backend.tests.helpers import engine as X
    from backend.tests.helpers.health_queries import statements

    names = ("still", "newer", "newest", "pinned", "hidden")
    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
        X.pipeline(c, "video", "Video Production", ({"name": "Edit", "owner": "assignee"},), manager="human:ana")
        roots = {
            name: X.new_task(c, "human:ana", f"Cut {name}", "video", assignee="human:ana")["conversation_id"]
            for name in names
        }
        secret = H.task_create(c, "human:cara", "Private plan", "Details.", "human:cara", private=True, lint=False)
    for name in names:
        say(api, roots[name], "@ben quick check on this cut", actor="human:ana")
    listed, _ = lane(api, "ben-test")
    assert set(listed) == set(roots.values())
    for name, root in roots.items():
        mark = {"item_ref": f"thread:{root}", "state": "done", "expected_version": listed[root]["item_version"]}
        put(api, "inbox/marks", mark | ({"pinned": True} if name == "pinned" else {}), token="ben-test")

    monkeypatch.setattr(R, "CATCH_UP_BATCH", 1)  # each root is a batch of its own
    scans = []

    def read():
        """{listed name: its version}, the list and the count agreeing; how often each scanned goes on `scans`."""
        body, by_list = statements(api, monkeypatch, "/api/v2/inbox?lane=threads", "ben-test")
        count, by_count = statements(api, monkeypatch, "/api/v2/inbox/count", "ben-test")
        assert count["lanes"]["threads"] == len(body["items"])
        # Told by its text, which no other read shares: the Done watermark join in _mentions_after.
        scans.append(
            [sum("ON m.conversation_id=t.id AND m.seq>t.done" in sql for sql in ran) for ran in (by_list, by_count)]
        )
        versions = {i["thread_id"]: int(i["item_version"]) for i in body["items"]}
        return {name: versions[root] for name, root in roots.items() if root in versions}

    def see(message_id, restricted, refs):
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE messages SET restricted=?, refs=? WHERE id=?", (restricted, refs, message_id))
        with api.app.state.store.read_transaction() as c:
            return threads.message_readable(c, threads.actor_viewer(c, "human:ben"), H.message(c, message_id))

    for root in roots.values():
        say(api, root, "Unrelated follow-up", actor="human:ana")
    assert set(read()) == {"pinned"}

    # The newer @s, each with chatter after it: a card's version is its @, not the chatter.
    ats = {
        name: say(api, roots[name], "@ben one more look", actor="human:ana")["id"]
        for name in ("newer", "newest", "pinned", "hidden")
    }
    for name in ats:
        say(api, roots[name], "More chatter", actor="human:ana")
    with api.app.state.store.read() as c:
        rows = {
            name: c.execute("SELECT seq, refs FROM messages WHERE id=?", (message_id,)).fetchone()
            for name, message_id in ats.items()
        }
        at_seqs = {name: int(row["seq"]) for name, row in rows.items()}
    assert not see(ats["hidden"], 1, json.dumps({"task": secret["id"]}))
    assert read() == {name: at_seqs[name] for name in ("newer", "newest", "pinned")}

    # Only the read check kept that @ out: once Ben may read it, its thread is back too.
    assert see(ats["hidden"], 0, rows["hidden"]["refs"])
    assert read() == at_seqs

    # Last, so a read that scans too often still shows that it lists the same threads.
    assert scans == [[0, 0], [1, 1], [1, 1]]


def test_slack_mentions_channel_card_is_the_mention_and_later_chatter_never_moves_it(api):
    """A mentions-mode Slack channel's card is the @ of the person: its line, sender, time and version are that
    message's, and it opens on it (`focus_message_id`). The channel's later chatter, a reply quoting the @ included,
    changes none of them, so a Done taken on the card as first seen still lands (no 409) and holds; a new @ brings the
    card back, now on the new message."""
    from backend import inbox_marks

    now = H.now()
    with api.app.state.store.transaction() as c:
        ch = threads.create(c, "human:ana", audience="company", title="#developer")["id"]
        c.execute(
            "INSERT INTO slack_thread_links(id,thread_id,channel_ref,channel_id,channel_name,state,linked_by,"
            "created_at,updated_at) VALUES ('lnk-dev',?,'#developer','C000888888','developer','active','human:ana',?,?)",
            (ch, now, now),
        )
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
            "VALUES ('fl-dev',?,?,1,'live','manual',?,?)",
            (ch, "human:ana", now, now),
        )
        asked = threads.post(c, "human:ben", ch, "@ana quick check on declined-card alerts")
        asked_at = c.execute("SELECT created_at FROM messages WHERE id=?", (asked["id"],)).fetchone()[0]

    first = lane(api, "ana-test")[0][ch]
    assert first["focus_message_id"] == asked["id"]
    assert first["line"].startswith("@ana quick check")
    assert first["created_at"] == asked_at

    with api.app.state.store.transaction() as c:
        threads.post(c, "human:cara", ch, "Upsells tickets are folded into one now")
        threads.post(c, "human:ben", ch, "Probably a good idea", in_reply_to=asked["id"])
        inbox_marks.collect(c, "human:ana")
    later = lane(api, "ana-test")[0][ch]
    assert {k: later[k] for k in ("item_version", "created_at", "line", "sender", "focus_message_id")} == {
        k: first[k] for k in ("item_version", "created_at", "line", "sender", "focus_message_id")
    }

    put(
        api,
        "inbox/marks",
        {"item_ref": f"thread:{ch}", "state": "done", "expected_version": first["item_version"]},
        token="ana-test",
    )
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:cara", ch, "Deploy finished")
        inbox_marks.collect(c, "human:ana")
    assert ch not in lane(api, "ana-test")[0]

    with api.app.state.store.transaction() as c:
        again = threads.post(c, "human:ben", ch, "@ana one more: the hotfix")
    back = lane(api, "ana-test")[0][ch]
    assert back["focus_message_id"] == again["id"]
    assert int(back["item_version"]) > int(first["item_version"])


def test_an_at_on_a_native_thread_opens_on_that_message(api):
    """Any @'d thread card names the @ it was raised for, so opening it lands there, not at the bottom."""
    root = members_thread(api, title="Pricing")
    asked = say(api, root, "@ana can you approve the price?")
    say(api, root, "I also updated the sheet.")
    assert lane(api, "ana-test")[0][root]["focus_message_id"] == asked["id"]
    assert "reply_thread_id" not in lane(api, "ana-test")[0][root]


def test_an_at_in_a_sub_thread_opens_on_it_and_replies_go_into_that_sub_thread(api):
    """An @ inside a sub-thread (a Slack thread reply) is where the card opens (the root's flat chat shows it), and the
    card names that sub-thread (`reply_thread_id`) so its reply box posts there, not at the root's top level."""
    root = members_thread(api, title="#developer")
    start = say(api, root, "Quick check on declined-card alerts", actor="human:ben")
    with api.app.state.store.transaction() as c:
        sub = threads.sub_thread(c, "human:ben", start["id"])["id"]
    asked = say(api, sub, "@ana please check that, thanks", actor="human:ben")
    card = lane(api, "ana-test")[0][root]
    assert card["focus_message_id"] == asked["id"]
    assert card["reply_thread_id"] == sub


def test_the_same_long_ask_from_one_person_in_two_threads_points_the_second_card_at_the_first(api):
    """Ben sends Ana the same full request in two threads: both cards stay in Main and the later one names the earlier
    (`matching_thread_ref`). A different ending is a different ask, and the private text never reaches the answer."""
    ask = (
        "@ana please review the vendor contract renewal, check the payment schedule against this quarter's budget,"
        " and tell me by Friday whether we sign it"
    )
    one = members_thread(api, title="Vendors")
    say(api, one, ask, actor="human:ben")
    two = members_thread(api, title="Contracts")
    say(api, two, ask, actor="human:ben")
    other = members_thread(api, title="Budget")
    say(api, other, ask + " or wait a month", actor="human:ben")
    different = members_thread(api, title="Finance")
    say(api, different, ask, actor="human:cara")

    body = get(api, "inbox?lane=threads", token="ana-test")
    cards = [i for i in body["items"] if i.get("thread_id") in (one, two, other)]
    assert sorted(i["thread_id"] for i in cards) == sorted([one, two, other])
    assert all(i["section"] == "main" for i in cards)
    first, second = [i for i in cards if i["thread_id"] in (one, two)]
    assert "matching_thread_ref" not in first
    assert second["matching_thread_ref"] == first["item_ref"]
    assert "matching_thread_ref" not in next(i for i in cards if i["thread_id"] == other)
    assert "matching_thread_ref" not in next(i for i in body["items"] if i["thread_id"] == different)
    assert "_matchable" not in json.dumps(body) and "_clarity_text" not in json.dumps(body)
    say(api, one, "Already signed.", actor="human:ben")
    assert all("matching_thread_ref" not in card for card in lane(api)[0].values())


def test_threads_older_than_45_days_stay_out_of_inbox_unless_pinned_snoozed_a_persons_or_active_in_subthread(api):
    """Unpinned, unsnoozed threads whose latest open-subtree activity is older than 45 days do not surface in Inbox;
    pinned threads, snoozed threads, a person's open @ of the reader and old roots with a recent subthread reply stay
    visible."""
    stale_ts = H.shift(H.now(), days=-(IT.INBOX_MAX_AGE_DAYS + 5))
    fresh_root = members_thread(api, title="Fresh")
    say(api, fresh_root, "@ana fresh question")

    setup_attempt(api, "finance")
    stale_root = members_thread(api, title="Stale")
    say(api, stale_root, "@ana old question", actor="bot:finance")

    persons_root = members_thread(api, title="A person's stale @")
    say(api, persons_root, "@ana old question")

    pinned_root = members_thread(api, title="Pinned stale")
    say(api, pinned_root, "@ana pinned old question")

    snoozed_root = members_thread(api, title="Snoozed stale")
    say(api, snoozed_root, "@ana snoozed old question")

    sub_root = members_thread(api, title="Old root with fresh subthread")
    parent_msg = say(api, sub_root, "@ana original question")
    with api.app.state.store.transaction() as c:
        sub = threads.sub_thread(c, "human:cara", parent_msg["id"])["id"]
    say(api, sub, "@ana recent follow-up")

    snoozed_ver = lane(api, "ana-test")[0][snoozed_root]["item_version"]
    put(
        api,
        "inbox/marks",
        {
            "item_ref": f"thread:{snoozed_root}",
            "state": "snoozed",
            "until": H.shift(H.now(), days=3),
            "expected_version": snoozed_ver,
        },
        token="ana-test",
    )

    closed_sub_root = members_thread(api, title="Old root with closed recent subthread")
    closed_parent_msg = say(api, closed_sub_root, "@ana original question", actor="bot:finance")
    with api.app.state.store.transaction() as c:
        closed_sub = threads.sub_thread(c, "human:cara", closed_parent_msg["id"])["id"]
    say(api, closed_sub, "@ana follow-up in closed sub")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET closed_at=? WHERE id=?", (H.now(), closed_sub))

    # Snoozed >45d task-thread @mention (reaches Inbox via `extra`, not main walk) stays in Snoozed.
    extra_task_root = task_thread(api)
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:ben", extra_task_root, "@ana snoozed task mention")
    extra_ver = lane(api, "ana-test")[0][extra_task_root]["item_version"]
    put(
        api,
        "inbox/marks",
        {
            "item_ref": f"thread:{extra_task_root}",
            "state": "snoozed",
            "until": H.shift(H.now(), days=3),
            "expected_version": extra_ver,
        },
        token="ana-test",
    )

    with api.app.state.store.transaction() as c:
        for rid in (stale_root, persons_root, pinned_root, snoozed_root, sub_root, closed_sub_root, extra_task_root):
            c.execute("UPDATE conversations SET created_at=?, last_message_at=? WHERE id=?", (stale_ts, stale_ts, rid))
            c.execute("UPDATE messages SET created_at=? WHERE conversation_id=?", (stale_ts, rid))

    put(api, "inbox/marks", {"item_ref": f"thread:{pinned_root}", "pinned": True}, token="ana-test")

    listed, _ = lane(api, "ana-test")
    assert fresh_root in listed
    assert stale_root not in listed, "unpinned >45d thread stays out of Inbox"
    assert persons_root in listed, "a person's unanswered @ is never dropped for age"
    assert closed_sub_root not in listed, "closed recent subthread must not revive a >45d root"
    assert pinned_root in listed, "pinned >45d thread stays visible"
    assert sub_root in listed, "old root with recent open subthread activity stays visible"
    snoozed_ids = {i["thread_id"] for i in get(api, "inbox?lane=threads&section=snoozed", token="ana-test")["items"]}
    assert snoozed_root in snoozed_ids, "snoozed >45d walk thread stays in Snoozed"
    assert extra_task_root in snoozed_ids, "snoozed >45d task-mention thread stays in Snoozed"


def test_thread_preview_skips_task_started_and_shows_older_mention(api):
    """A thread raised by an older @mention displays the actual mention line/sender instead of a newer unrelated post
    or a quiet `Started task:` notice."""
    now = H.now()
    with api.app.state.store.transaction() as c:
        root = threads.create(c, "human:ana", audience="company", title="Release train")["id"]
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
            "VALUES ('f-rt',?, 'human:ben', 1, 'live', 'manual', ?, ?)",
            (root, now, now),
        )
        threads.post(c, "human:ana", root, "Hey @ben please approve hotfix")
        threads.post(c, "human:ana", root, "Follow-up unrelated note to nobody")
        H._write_message(
            c,
            H.TICO_ACTOR,
            "human:ben",
            "Started task: Release 2026-12-18.1",
            H.conversation(c, root),
            "notice",
            {"task": "t-1", "task_started": True, "quiet": True},
            None,
            None,
        )
        # Also verify a non-mention thread skips Started task: when picking its preview line.
        quiet_root = threads.create(c, "human:ana", audience="company", title="Quiet thread")["id"]
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
            "VALUES ('f-qt',?, 'human:ben', 1, 'live', 'manual', ?, ?)",
            (quiet_root, now, now),
        )
        threads.post(c, "human:ana", quiet_root, "Actual discussion message")
        H._write_message(
            c,
            H.TICO_ACTOR,
            "human:ben",
            "Started task: Subtask",
            H.conversation(c, quiet_root),
            "notice",
            {"task": "t-2", "task_started": True, "quiet": True},
            None,
            None,
        )

    listed, _ = lane(api, "ben-test")
    assert "please approve hotfix" in listed[root]["line"]
    assert listed[root]["sender"] == "human:ana"
    assert listed[quiet_root]["line"] == "Actual discussion message"


def test_a_root_the_person_wrote_last_is_hidden_and_never_asked_about_until_someone_else_writes(api, monkeypatch):
    """Sent mail: a root whose newest message (anywhere in its open subtree) is the person's own, typed by them or
    posted as them, leaves the main list for Hidden ("You wrote last"), and Decide is not asked about it. The next
    message from anyone else brings it back, and a pin keeps it."""
    from backend import judge
    from backend.tests.helpers.inbox_cache import FakeDecide

    setup_attempt(api, "finance")
    with api.app.state.store.transaction() as c:
        chat = threads.dm(c, "human:ana", ["bot:finance"], title="Finance")["id"]
    say(api, chat, "Numbers are in.", actor="bot:finance")
    say(api, chat, "Please cut the release now.", actor="human:ana")
    room = members_thread(api, title="Launch")
    say(api, room, "@ana which date?")
    say(api, room, "Plan is up.", actor="bot:finance")
    real = IT._mine_last
    monkeypatch.setattr(IT, "_mine_last", lambda c, me, newest: set())
    assert chat in lane(api)[0], "without the rule, the person's own last word is in the main list"
    monkeypatch.setattr(IT, "_mine_last", real)

    fake = FakeDecide()
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: fake)
    inbox_cache.CACHE.clear()
    try:
        put(api, "inbox/rules", {"rules": "Hide what I name."}, token="ana-test")
        lane(api)
        assert inbox_cache.idle(10)
        listed = lane(api)[0]
        assert chat not in listed and room in listed
        asked = {item["title"] for call in fake.calls for item in call}
        assert "Launch" in asked and "Finance" not in asked, asked
        hidden = {i["thread_id"]: i for i in get(api, "inbox?lane=threads&section=hidden", token="ana-test")["items"]}
        assert hidden[chat]["hidden_by"] == "You wrote last"
        count = get(api, "inbox/count", token="ana-test")
        assert count["lanes"]["threads"] == len(listed) and count["hidden"] == 1
    finally:
        assert inbox_cache.idle(10)
        inbox_cache.CACHE.clear()

    say(api, chat, "Cutting it.", actor="bot:finance")
    assert chat in lane(api)[0], "someone else wrote: back in the main list"
    with api.app.state.store.transaction() as c:  # an agent or the Assistant posting as her is her word too
        threads.post(c, "human:ana", chat, "Thanks.")
    assert chat not in lane(api)[0]
    put(api, "inbox/marks", {"item_ref": "thread:" + chat, "pinned": True}, token="ana-test")
    assert chat in lane(api)[0], "a pin keeps it where it is"


def test_an_at_of_the_person_keeps_no_root_they_wrote_last_in_main(api):
    """The shapes TIDY showed: a chat with an agent that @'d them, answered "Ana here: ... @ana" (her own @ is no one
    asking), a room an agent @'d them in, answered with an update, and a task's thread a person @'d them on, answered.
    Each is still `mention` and `direct`, and each is in Hidden ("You wrote last"), in the list and in the count; only
    a newer @ by someone else brings one back."""
    setup_attempt(api, "finance")
    with api.app.state.store.transaction() as c:
        chat = threads.dm(c, "human:ana", ["bot:finance"], title="Chat with Release Owner")["id"]
    say(api, chat, "@ana shall I cut one?", actor="bot:finance")
    say(api, chat, "Ana here: please cut a release now @ana", actor="human:ana")
    disk = members_thread(api, title="Health: Disk space")
    say(api, disk, "@ana disk is at 91%", actor="bot:finance")
    say(api, disk, "Update from Ana: cleaned it up.", actor="human:ana")
    task = task_thread(api)
    say(api, task, "@ana can you check?", actor="human:cara")
    say(api, task, "Checked.", actor="human:ana")
    shapes = {chat, disk, task}

    assert not shapes & set(lane(api)[0])
    hidden = {i["thread_id"]: i for i in get(api, "inbox?lane=threads&section=hidden", token="ana-test")["items"]}
    for rid in shapes:
        assert hidden[rid]["mention"] and hidden[rid]["direct"], hidden[rid]
        assert hidden[rid]["hidden_by"] == "You wrote last"
    assert get(api, "inbox/count", token="ana-test")["lanes"]["threads"] == 0

    say(api, disk, "@ana it is back at 95%", actor="bot:finance")
    say(api, task, "@ana one more?", actor="human:cara")
    listed = lane(api)[0]
    assert disk in listed and task in listed and chat not in listed


def test_an_at_on_a_task_sub_thread_the_person_wrote_after_is_hidden(api, monkeypatch):
    """A person's @ of Ana in a sub-thread of a task's thread, unanswered there, and Ana's newer word in the task's
    own thread, all read: the walk does not raise the root, the open @ does (`extra`), and it is in Hidden ("You wrote
    last"): her newest word in the root answers it."""
    task = task_thread(api)
    first = say(api, task, "Draft is up.", actor="human:ben")
    with api.app.state.store.transaction() as c:
        sub = threads.sub_thread(c, "human:ben", first["id"])["id"]
    say(api, sub, "@ana can you approve?", actor="human:ben")
    say(api, task, "Looking at the numbers first.", actor="human:ana")
    with api.app.state.store.transaction() as c:
        threads.mark_all_read(c, ana_viewer(api), task)  # nothing unread: only the open @ brings the root in
    walked = []
    real_walk = IT.R._walk
    monkeypatch.setattr(
        IT.R, "_walk", lambda *a, **k: (walked.append(it["row"]["id"]) or it for it in real_walk(*a, **k))
    )

    assert task not in lane(api)[0]
    assert task not in walked, "the root came in through `extra`"
    hidden = {i["thread_id"]: i for i in get(api, "inbox?lane=threads&section=hidden", token="ana-test")["items"]}
    assert hidden[task]["mention"] and hidden[task]["hidden_by"] == "You wrote last"

    monkeypatch.setattr(IT, "_mine_last", lambda c, me, newest: set())
    assert task in lane(api)[0], "without the rule, the open @ is in the main list"


def hidden_threads(api, token="ana-test"):
    return {i["thread_id"]: i for i in get(api, "inbox?lane=threads&section=hidden", token=token)["items"]}


def test_an_at_on_a_pipeline_tasks_thread_the_person_answered_is_hidden_and_keeps_its_version(api):
    """The TIDY shape: a Backlog task's thread (a pipeline's, read in mentions mode) an agent @'d them on, answered in
    the thread. Its card's version is the @ (`mention_versions`), but the rule reads the root's newest message, theirs:
    the card is in Hidden ("You wrote last"), at the @'s version, in the list and in the count; a newer @ brings it
    back."""
    setup_attempt(api, "finance")
    post(api, "pipelines/backlog", {"name": "Backlog", "prefix": "B", "stages": [{"id": "bugs", "name": "Bugs"}]})
    with api.app.state.store.transaction() as c:
        made = H.task_create(c, "human:ana", "Billing token", "Details.", "bot:finance", pipeline="backlog", lint=False)
    task = made["conversation_id"]
    asked = say(api, task, "@ana low-severity hardening, filed for you", actor="bot:finance")
    first = lane(api)[0][task]
    assert first["item_version"] == str(asked["seq"]), "a pipeline's thread is read in mentions mode: the @ is its card"

    say(api, task, "Being fixed in batch D50031.", actor="human:ana")
    listed = lane(api)[0]
    assert task not in listed
    hidden = hidden_threads(api)
    assert hidden[task]["hidden_by"] == "You wrote last" and hidden[task]["mention"]
    assert hidden[task]["item_version"] == first["item_version"], "the card's version is still its @"
    count = get(api, "inbox/count", token="ana-test")
    assert count["lanes"]["threads"] == len(listed) and count["hidden"] == len(hidden)

    again = say(api, task, "@ana one more on this", actor="bot:finance")
    back = lane(api)[0][task]
    assert back["item_version"] == str(again["seq"])


def test_a_slack_at_the_person_answered_in_its_own_slack_thread_is_hidden_and_chatter_elsewhere_answers_nothing(api):
    """The TIDY #developer shape: a mentions-mode Slack channel's card is its @. The person's word elsewhere in the
    channel answers nothing; their reply in the @'s own Slack thread (the sub-thread started on a top-level @, or the
    sub-thread the @ is in) puts the card in Hidden ("You wrote last"), at the @'s version, in the list and in the count.
    Anyone else's newer word in that Slack thread, or a newer @, brings it back."""
    now = H.now()
    with api.app.state.store.transaction() as c:
        ch = threads.create(c, "human:ana", audience="company", title="#developer")["id"]
        c.execute(
            "INSERT INTO slack_thread_links(id,thread_id,channel_ref,channel_id,channel_name,state,linked_by,"
            "created_at,updated_at) VALUES ('lnk-dev',?,'#developer','C000888888','developer','active','human:ana',?,?)",
            (ch, now, now),
        )
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
            "VALUES ('fl-dev',?,?,1,'live','manual',?,?)",
            (ch, "human:ana", now, now),
        )
    asked = say(api, ch, "@ana quick check on declined-card alerts", actor="human:ben")
    first = lane(api)[0][ch]
    assert first["item_version"] == str(asked["seq"])

    say(api, ch, "Morning all, deploy is out", actor="human:ana")
    assert ch in lane(api)[0], "her word elsewhere in the channel answers nothing"

    with api.app.state.store.transaction() as c:
        slack_thread = threads.sub_thread(c, "human:ana", asked["id"])["id"]
    say(api, slack_thread, "Checking, I moved that off Zapier", actor="human:ana")
    listed = lane(api)[0]
    assert ch not in listed
    hidden = hidden_threads(api)
    assert hidden[ch]["hidden_by"] == "You wrote last" and hidden[ch]["item_version"] == first["item_version"]
    count = get(api, "inbox/count", token="ana-test")
    assert count["lanes"]["threads"] == len(listed) and count["hidden"] == len(hidden)

    say(api, slack_thread, "Thanks, still seeing two today", actor="human:ben")
    assert ch in lane(api)[0], "Ben wrote after her in the Slack thread: back in main"

    # An @ inside a Slack thread, answered in that same Slack thread.
    start = say(api, ch, "Release notes for today", actor="human:cara")
    with api.app.state.store.transaction() as c:
        other = threads.sub_thread(c, "human:cara", start["id"])["id"]
    again = say(api, other, "@ana can you approve these?", actor="human:cara")
    assert lane(api)[0][ch]["item_version"] == str(again["seq"])
    say(api, slack_thread, "Two left, both old", actor="human:ana")
    assert ch in lane(api)[0], "her reply in another Slack thread answers nothing"
    say(api, other, "Approved.", actor="human:ana")
    assert ch not in lane(api)[0]
    assert hidden_threads(api)[ch]["item_version"] == str(again["seq"])


def test_unread_dm_surfaces_older_readable_message_behind_hidden_newest_message(api):
    """When a DM's newest unread message is restricted to a private task the viewer cannot read, _unread_dms falls back
    through older unread messages in batches and still surfaces the DM if an earlier unread message is readable."""
    private_task = post(
        api,
        "tasks",
        {"owner": "ops", "title": "Private audit", "body": "Ben only", "private": True},
        token="ben-test",
    )
    dm = post(api, "threads/dm", {"members": ["human:ben"]}, token="cara-test")["id"]
    say(api, dm, "Plain unread note for Cara", actor="human:ben")
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:ben", dm, "Private task update", refs={"task": private_task["id"]})
    with api.app.state.store.read_transaction() as c:
        v = threads.viewer(api.app.state.auth, api.app.state.auth.identity_for_actor(c, "human:cara"))
        assert dm in IT._unread_dms(c, v)


def test_mentions_mode_pipeline_task_keeps_later_replies_and_board_pipeline_for_ranking(api):
    """A mentions-mode pipeline task thread keeps its mention_versions item_version while preserving later task
    replies for clarity/rewrites (unlike a mentions-mode Slack channel, which drops unrelated top-level chatter),
    and passes its board pipeline name to rank-only score_input without leaking private fields in public output."""
    setup_attempt(api, "finance")
    post(api, "pipelines/releases", {"name": "Releases", "prefix": "R", "stages": [{"id": "check", "name": "Check"}]})
    with api.app.state.store.transaction() as c:
        made = H.task_create(c, "human:ana", "Hotfix 1.2", "Details.", "bot:finance", pipeline="releases", lint=False)
        gen = H.task_create(c, "human:ana", "General ask", "Details.", "bot:finance", lint=False)
        ch = threads.create(c, "human:ana", audience="company", title="#ops")["id"]
        now = H.now()
        c.execute(
            "INSERT INTO slack_thread_links(id,thread_id,channel_ref,channel_id,channel_name,state,linked_by,"
            "created_at,updated_at) VALUES ('lnk-ops',?,'#ops','C000999999','ops','active','human:ana',?,?)",
            (ch, now, now),
        )
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
            "VALUES ('fl-ops',?,?,1,'live','manual',?,?)",
            (ch, "human:ana", now, now),
        )
    task_root = made["conversation_id"]
    gen_root = gen["conversation_id"]
    asked = say(api, task_root, "@ana approve hotfix 1.2?", actor="bot:finance")
    say(api, task_root, "Live in production since 03:30 UTC.", actor="bot:finance")
    say(api, gen_root, "@ana quick check on general task?", actor="bot:finance")
    say(api, ch, "@ana check ops alert", actor="human:ben")
    say(api, ch, "Unrelated channel chatter", actor="human:ben")

    with api.app.state.store.read_transaction() as c:
        who = api.app.state.auth.identity_for_actor(c, "human:ana")
        cards, _, _ = IT.items(c, api.app.state.auth, who)
        by_tid = {cd["thread_id"]: cd for cd in cards}
        tcard = by_tid[task_root]
        assert tcard["item_version"] == str(asked["seq"])
        assert tcard["_clarity_replies"] == [("other", "Live in production since 03:30 UTC.")]
        assert "_clarity_replies" not in by_tid[ch], "Slack top-level chatter stays excluded"

        rank_in = inbox.score_input(tcard, set(), include_clarity=True, include_board=True)
        assert rank_in["pipeline"] == "Releases"
        assert rank_in["replies"] == [{"from": "other", "text": "Live in production since 03:30 UTC."}]
        assert "pipeline" not in inbox.score_input(tcard, set()), "folds/tidy input stays unchanged"
        assert "pipeline" not in inbox.score_input(by_tid[gen_root], set(), include_board=True), (
            "General is not a board"
        )

    public_items = {i["thread_id"]: i for i in get(api, "inbox?lane=threads", token="ana-test")["items"]}
    assert not any(k.startswith("_") for k in public_items[task_root])


def test_extra_on_tasks_mentions_mode_root_matches_readable_version_and_marks_done(api, monkeypatch):
    """An unwalked mentions-mode pipeline task entering via `extra` (`on_tasks`) uses `mention_versions` (matching
    `readable_version` so marking Done at `item_version` succeeds) while `_mine_last` still reads raw activity."""
    setup_attempt(api, "finance")
    post(api, "pipelines/releases", {"name": "Releases", "prefix": "R", "stages": [{"id": "check", "name": "Check"}]})
    with api.app.state.store.transaction() as c:
        made = H.task_create(c, "human:ben", "Hotfix 1.3", "Details.", "bot:finance", pipeline="releases", lint=False)
    task_root = made["conversation_id"]
    asked = say(api, task_root, "@ana approve hotfix 1.3?", actor="bot:finance")
    say(api, task_root, "Live in production.", actor="bot:finance")
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM thread_followers WHERE thread_id=? AND actor='human:ana'", (task_root,))

    monkeypatch.setattr(IT.R, "_walk", lambda *a, **k: iter(()))
    card = lane(api)[0][task_root]
    assert card["item_version"] == str(asked["seq"])
    put(
        api,
        "inbox/marks",
        {"item_ref": card["item_ref"], "state": "done", "expected_version": card["item_version"]},
        token="ana-test",
    )
    assert task_root not in lane(api)[0]


def test_non_mention_pipeline_reply_invalidates_cached_hide_in_inbox_count(api, monkeypatch):
    """Astra S1: a non-mention reply on a mentions-mode pipeline task thread changes its clarity input without moving
    `item_version` (the mark version). `GET /api/v2/inbox/count` must still see the rank-version change and stop
    reapplying the stale cached Hide."""
    setup_attempt(api, "finance")
    post(api, "pipelines/releases", {"name": "Releases", "prefix": "R", "stages": [{"id": "check", "name": "Check"}]})
    with api.app.state.store.transaction() as c:
        made = H.task_create(c, "human:ana", "Hotfix 1.5", "Details.", "bot:finance", pipeline="releases", lint=False)
        c.execute(
            "INSERT OR REPLACE INTO preferences(actor,key,value,updated_at) VALUES ('human:ana',?,?,?)",
            (inbox.RULES_PREF, json.dumps({"text": "Hide resolved updates", "rewrite": {"enabled": True}}), H.now()),
        )
    task_root = made["conversation_id"]
    asked = say(api, task_root, "@ana approve hotfix 1.5?", actor="bot:finance")
    say(api, task_root, "Resolved and live.", actor="bot:finance")

    monkeypatch.setattr(inbox_cache, "engine_for", lambda *a, **k: object())

    def fake_rank(store, person, rules, wanted, engine, **kw):
        verdicts = {}
        for w in wanted:
            key = inbox_cache.key_of(
                person, rules, w.item_ref, w.state, include_clarity=bool(kw.get("include_clarity"))
            )
            replies = " ".join(r["text"] for r in w.state.get("replies") or ())
            v = (
                inbox_cache.Verdict(0.2, 0.1, 0.95)
                if "Still need" not in replies
                else inbox_cache.Verdict(2.5, 0.9, 0.05)
            )
            inbox_cache.CACHE.lookup(key, True, item_version=w.cache_version or w.item_version)
            inbox_cache.CACHE.land(key, v)
            verdicts[w.item_ref] = v
        return inbox_cache.Ranking(verdicts, "rules", False)

    monkeypatch.setattr(inbox_cache, "rank", fake_rank)
    first_list = get(api, "inbox?lane=threads", token="ana-test")
    assert first_list["counts"]["lanes"]["threads"] == 0 and first_list["counts"]["hidden"] == 1
    assert get(api, "inbox/count", token="ana-test")["lanes"]["threads"] == 0

    say(api, task_root, "Still need your approval on rollback.", actor="bot:finance")
    count = get(api, "inbox/count", token="ana-test")
    assert count["lanes"]["threads"] == 1 and count["hidden"] == 0, "stale Hide must not survive a new task reply"
    listed = {i["thread_id"]: i for i in get(api, "inbox?lane=threads", token="ana-test")["items"]}
    assert listed[task_root]["item_version"] == str(asked["seq"]), "mark version stays at the @"


def test_woken_snooze_on_mentions_mode_slack_channel_ignores_unrelated_channel_chatter(api):
    """Neon S1: a woken snooze on a mentions-mode Slack channel entering via `extra` must not be hidden as 'You wrote
    last' just because the person wrote an unrelated top-level message in the channel."""
    now = H.now()
    with api.app.state.store.transaction() as c:
        ch = threads.create(c, "human:ana", audience="company", title="#ops-snooze")["id"]
        c.execute(
            "INSERT INTO slack_thread_links(id,thread_id,channel_ref,channel_id,channel_name,state,linked_by,"
            "created_at,updated_at) VALUES ('lnk-ops-sn',?,'#ops-snooze','C000777777','ops-snooze','active','human:ana',?,?)",
            (ch, now, now),
        )
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
            "VALUES ('fl-ops-sn',?,?,1,'live','manual',?,?)",
            (ch, "human:ana", now, now),
        )
    asked = say(api, ch, "@ana check this alert", actor="human:ben")
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    put(
        api,
        "inbox/marks",
        {"item_ref": "thread:" + ch, "state": "snoozed", "until": future, "expected_version": str(asked["seq"])},
        token="ana-test",
    )
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE inbox_marks SET until=? WHERE item_ref=?", (past, "thread:" + ch))
    say(api, ch, "Unrelated top-level channel post", actor="human:ana")
    assert ch in lane(api)[0], "woken snooze returns to main despite unrelated top-level channel message"


def test_opted_in_done_notice_on_mentions_mode_pipeline_task_marks_done_without_409(api):
    """Astra S2: an opted-in Done notice (`told_extra`) on a finished mentions-mode pipeline task that had an earlier
    @mention uses raw activity consistently across list, `readable_version`, and `PUT /inbox/marks`."""
    setup_attempt(api, "finance")
    post(api, "pipelines/releases", {"name": "Releases", "prefix": "R", "stages": [{"id": "check", "name": "Check"}]})
    with api.app.state.store.transaction() as c:
        made = H.task_create(c, "human:ben", "Hotfix 1.6", "Details.", "bot:finance", pipeline="releases", lint=False)
        c.execute(
            "INSERT INTO task_notify_done(task_id,actor,created_at) VALUES (?, 'human:ana', ?)", (made["id"], H.now())
        )
    task_root = made["conversation_id"]
    asked = say(api, task_root, "@ana approve hotfix 1.6?", actor="bot:finance")
    post(api, f"tasks/{made['id']}/done", {"note": "shipped"}, token="ben-test")
    card = lane(api)[0][task_root]
    assert int(card["item_version"]) > int(asked["seq"]), "Done notice uses its own newer activity seq"
    put(
        api,
        "inbox/marks",
        {"item_ref": card["item_ref"], "state": "done", "expected_version": card["item_version"]},
        token="ana-test",
    )
    assert task_root not in lane(api)[0]
