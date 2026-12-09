"""The Inbox's Threads lane (backend/inbox_threads.py) reads a bot and a person alike: an open @ of the person or a
reply to them, on a task's own thread too, and an unread DM each list their root, and none of it is a Needs-you wait
(C28). A crowd of bots cannot bury the person's threads: roots bots alone raised are capped per bot and in all, while
a root a person raised, a pinned one and every thread's history stay. The threads sidebar's first group reads the same
rule. Fictional people only: ana (the person read), ben (owner of the task), cara (the thread's maker), finance and ops
(bots)."""

from datetime import datetime, timedelta, timezone

from backend import hubdb as H
from backend import inbox_cache
from backend import inbox_threads as IT
from backend import thread_rail as R
from backend import threads
from backend.auth import Identity
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend.tests.helpers.api import get, put, setup_attempt, unrelated_task_managers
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


def test_finished_dream_threads_without_open_mentions_are_left_out_of_inbox(api):
    """Completed bot self-maintenance Dreams do not clutter Inbox Threads, while open Dreams or Dreams with an open
    @mention still appear."""
    from backend import dream

    setup_attempt(api, "finance")
    now = H.now()

    def follow(c, root):
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
            "VALUES (?,?,?,1,'live','manual',?,?)",
            (f"f-{root}", root, "human:ana", now, now),
        )

    with api.app.state.store.transaction() as c:
        done_dream = H.task_create(
            c, "human:ana", "Tidy Finance's instructions and memory", "Details.", "bot:finance", lint=False
        )
        H.event(c, "human:ana", dream.MARK, done_dream["id"], {})
        done_root = done_dream["conversation_id"]
        follow(c, done_root)
        H.task_done(c, "bot:finance", done_dream["id"], "Tidied.", seen_version=done_dream["version"])

        open_dream = H.task_create(
            c, "human:ana", "Tidy Finance's instructions and memory", "Details.", "bot:finance", lint=False
        )
        H.event(c, "human:ana", dream.MARK, open_dream["id"], {})
        open_root = open_dream["conversation_id"]
        follow(c, open_root)

        mentioned_dream = H.task_create(c, "human:ana", "Dream", "Details.", "bot:finance", lint=False)
        H.event(c, H.TICO_ACTOR, dream.AUTO_MARK, mentioned_dream["id"], {})
        mention_root = mentioned_dream["conversation_id"]
        follow(c, mention_root)
        H.task_done(c, "bot:finance", mentioned_dream["id"], "Tidied.", seen_version=mentioned_dream["version"])

        threads.post(c, "human:ben", done_root, "Finished tidying memory.")
        threads.post(c, "human:ben", open_root, "Checking memory.")
        threads.post(c, "bot:finance", mention_root, "@ana quick question on memory.")

    listed, _ = lane(api)
    assert done_root not in listed, "finished Dream without @mention is excluded"
    assert open_root in listed, "open Dream stays visible"
    assert mention_root in listed, "Dream with open @mention stays visible"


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
