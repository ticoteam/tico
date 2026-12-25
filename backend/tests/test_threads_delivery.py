"""Who a thread message reaches, over real SQLite: following on a mention (never on a post), the unsolicited cap per
delivery, a message that names nobody reaching only live followers, one batched run for a bot's digest, what never wakes a bot, what a join leaves
unread, what an edit or delete changes, retention, and one webhook event per message. Fictional people only: ana (owner),
ben and cara (humans); the bots come from the api fixture.
"""

import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend import file_library, thread_bot_digest, thread_retention, thread_webhooks, threads
from backend import system_routines as SR
from backend.store import H
from backend.tests.helpers.api import headers, post  # noqa: F401  (the fixture and its helpers)
from backend.tests.helpers.threads_delivery import bot_post, delivery, new_thread, queued_job, rows, say


def follower(api, thread_id, actor):
    found = rows(
        api,
        "SELECT following, notify, last_read_seq FROM thread_followers WHERE thread_id=? AND actor=?",
        thread_id,
        actor,
    )
    return found[0] if found else None


def on_digest(api, bot, thread_id):
    with api.app.state.store.transaction() as c:
        threads.follow(c, threads.actor_viewer(c, bot), thread_id, notify="digest")


def edit(api, message_id, text, token="ana-test"):
    response = api.patch(f"/api/v2/messages/{message_id}", json={"text": text}, headers=headers(token))
    assert response.status_code == 200, response.text
    return response.json()


def delete(api, message_id, token="ana-test"):
    response = api.delete(f"/api/v2/messages/{message_id}", headers=headers(token))
    assert response.status_code == 200, response.text
    return response.json()


# ----------------------------------------------------------------------------- following (18)
def test_posting_never_follows_but_a_reply_does_and_keeps_the_read_mark(api):
    thread = new_thread(api, audience="company")
    first = say(api, thread["id"], "First")
    seq = first["seq"]
    api.post(f"/api/v2/threads/{thread['id']}/read", json={"seq": seq}, headers=headers("ben-test"))
    assert follower(api, thread["id"], "human:ben")["following"] == 0
    mine = say(api, thread["id"], "Mine", token="ben-test")
    assert follower(api, thread["id"], "human:ben")["following"] == 0, "posting follows nobody (D4)"
    response = api.post(
        f"/api/v2/threads/{thread['id']}/messages",
        json={"text": "Noted", "in_reply_to": mine["id"]},
        headers=headers("cara-test"),
    )
    assert response.status_code == 200, response.text
    assert delivery(api, response.json()["id"], "human:ben")["reason"] == "reply"
    row = follower(api, thread["id"], "human:ben")
    assert row["following"] == 1 and row["last_read_seq"] >= seq


def test_a_mention_follows_and_keeps_the_notify_level_but_a_dm_delivery_never_undoes_an_unfollow(api):
    thread = new_thread(api, audience="company")
    seq = say(api, thread["id"], "First")["seq"]
    api.post(f"/api/v2/threads/{thread['id']}/read", json={"seq": seq}, headers=headers("cara-test"))
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE thread_followers SET notify='digest' WHERE thread_id=? AND actor='human:cara'", (thread["id"],)
        )
    say(api, thread["id"], "Over to @cara")
    row = follower(api, thread["id"], "human:cara")
    assert (row["following"], row["notify"], row["last_read_seq"]) == (1, "digest", seq)

    dm = api.post("/api/v2/threads/dm", json={"members": ["human:ben"], "text": "Hello"}, headers=headers()).json()
    assert api.delete(f"/api/v2/threads/{dm['id']}/follow", headers=headers("ben-test")).status_code == 200
    say(api, dm["id"], "Still there?")
    assert follower(api, dm["id"], "human:ben")["following"] == 0


def test_me_follows_is_whether_a_message_naming_nobody_reaches_you(api):
    """The composer offers Follow until `me.follows`: a member who only joined a chat is not reached by a message
    naming nobody (threads.plan), its starter and anyone who follows are."""
    thread = new_thread(api, members=("human:ben",))
    me = lambda token: api.get(f"/api/v2/threads/{thread['id']}", headers=headers(token)).json()["me"]  # noqa: E731
    assert me("ben-test")["following"] is True and me("ben-test")["follows"] is False
    assert me("ana-test")["follows"] is True, "the starter follows"
    assert delivery(api, say(api, thread["id"], "Budget is in")["id"], "human:ben") is None
    assert api.put(f"/api/v2/threads/{thread['id']}/follow", json={}, headers=headers("ben-test")).status_code == 200
    assert me("ben-test")["follows"] is True
    assert delivery(api, say(api, thread["id"], "Budget is out")["id"], "human:ben")["reason"] == "follower"


def test_a_further_delivery_over_the_cap_is_not_delivered_and_its_author_is_told(
    api, monkeypatch, inside_one_half_hour
):
    monkeypatch.setattr(H, "UNSOLICITED_PER_DAY", 1)
    thread = new_thread(api, audience="company")
    first = bot_post(api, "bot:ops", thread["id"], "One for @ben")
    assert delivery(api, first["id"], "human:ben")["unsolicited"] == 1
    second = bot_post(api, "bot:ops", thread["id"], "Two for @ben")
    assert delivery(api, second["id"], "human:ben") is None
    assert {"rule": "unsolicited_cap", "actor": "human:ben"} in second["warnings"]
    assert second["body"] == "Two for @ben"  # the message itself stays in the thread


# ----------------------------------------------------------------------------- the unsolicited cap (19)


def test_each_person_on_a_post_is_classified_on_their_own(api):
    thread = new_thread(api, audience="company")
    say(api, thread["id"], "@ops can you check this?", token="ben-test")
    answer = bot_post(api, "bot:ops", thread["id"], "Done @ben, and fyi @cara")
    assert delivery(api, answer["id"], "human:ben")["unsolicited"] == 0
    assert delivery(api, answer["id"], "human:cara")["unsolicited"] == 1


def test_opening_a_home_asks_for_nothing_but_opening_a_dm_does(api):
    with api.app.state.store.transaction() as c:
        home = threads.home(c, "bot:ops", create=True)
    say(api, home["id"], "Morning", token="ben-test")
    with api.app.state.store.transaction() as c:
        assert threads.solicited(c, home["id"], "bot:ops", "human:ben", addressed=False)
    bot_post(api, "bot:ops", home["id"], "Morning")
    with api.app.state.store.transaction() as c:
        assert not threads.solicited(c, home["id"], "bot:ops", "human:ben")
        assert not threads.solicited(c, home["id"], "bot:ops", "human:ben", addressed=False)

    dm = api.post(
        "/api/v2/threads/dm", json={"members": ["bot:ops"], "text": "Hello"}, headers=headers("ben-test")
    ).json()
    bot_post(api, "bot:ops", dm["id"], "Hello")
    with api.app.state.store.transaction() as c:
        assert threads.solicited(c, dm["id"], "bot:ops", "human:ben", addressed=False)


# ----------------------------------------------------------------------------- followers, no routing (20, D14)
def on_live(api, bot, thread_id):
    with api.app.state.store.transaction() as c:
        threads.follow(c, threads.actor_viewer(c, bot), thread_id, notify="live")


def test_a_message_naming_nobody_reaches_only_the_live_followers(api):
    thread = new_thread(api, members=("human:ben", "bot:ops", "bot:cpo", "bot:assistant"))
    # Bots in a chat follow it at mentions: a message naming nobody wakes none of them, and nothing asks a model.
    quiet = say(api, thread["id"], "Who can look at the budget?")
    assert all(delivery(api, quiet["id"], b) is None for b in ("bot:ops", "bot:cpo", "bot:assistant"))
    on_live(api, "bot:cpo", thread["id"])
    message = say(api, thread["id"], "Anyone?")
    row = delivery(api, message["id"], "bot:cpo")
    assert row["reason"] == "follower" and row["carrier_id"] and queued_job(api, row["carrier_id"]) == "queued"
    assert delivery(api, message["id"], "bot:ops") is None
    assert rows(api, "SELECT 1 FROM events WHERE action='judge.call'") == []


def test_a_bots_plain_post_reaches_a_following_bot_at_its_next_turn_and_a_mention_or_flag_wakes_it(api):
    thread = new_thread(api, members=("human:ben", "bot:ops", "bot:cpo"))
    on_live(api, "bot:cpo", thread["id"])
    plain = bot_post(api, "bot:ops", thread["id"], "A status line")
    row = delivery(api, plain["id"], "bot:cpo")
    assert row["reason"] == "follower" and row["mode"] == "defer" and not row["carrier_id"]
    # A bot's @mention is addressed: it goes by the way (Steer), not the bot-to-bot hold.
    named = bot_post(api, "bot:ops", thread["id"], "@cpo can you take this?")
    row = delivery(api, named["id"], "bot:cpo")
    assert row["reason"] == "mention" and row["carrier_id"] and queued_job(api, row["carrier_id"]) == "queued"
    flagged = bot_post(api, "bot:ops", thread["id"], "@cpo this one is urgent", refs={"needs_action": True})
    row = delivery(api, flagged["id"], "bot:cpo")
    assert row["reason"] == "mention" and row["carrier_id"] and queued_job(api, row["carrier_id"]) == "queued"


def test_muted_and_mentions_followers_get_only_what_addresses_them(api):
    thread = new_thread(api, audience="company")
    say(api, thread["id"], "Hello @ben", token="ana-test")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE thread_followers SET notify='muted' WHERE thread_id=? AND actor='human:ben'", (thread["id"],))
    plain = say(api, thread["id"], "Plain news")
    assert delivery(api, plain["id"], "human:ben") is None
    named = say(api, thread["id"], "Over to @ben")
    assert delivery(api, named["id"], "human:ben")["reason"] == "mention"


# ----------------------------------------------------------------------------- bot digests (21)
def test_a_digest_bot_gets_one_run_for_all_its_deliveries_with_no_words_in_the_notice(api):
    store = api.app.state.store
    first = new_thread(api, audience="company", title="One")
    second = new_thread(api, audience="company", title="Two")
    on_digest(api, "bot:ops", first["id"])
    on_digest(api, "bot:ops", second["id"])
    sent = [
        say(api, first["id"], "Secret number 41"),
        say(api, first["id"], "Secret number 42"),
        say(api, second["id"], "Secret number 43"),
    ]
    assert all(delivery(api, m["id"], "bot:ops")["mode"] == "digest" for m in sent)
    jobs_before = rows(api, "SELECT id FROM jobs WHERE bot_id='ops'")

    assert thread_bot_digest.sweep(store) == 1
    settled = [delivery(api, m["id"], "bot:ops") for m in sent]
    assert {d["state"] for d in settled} == {"delivered"} and len({d["carrier_id"] for d in settled}) == 1
    notice = rows(api, "SELECT * FROM messages WHERE id=?", settled[0]["carrier_id"])[0]
    assert "Secret" not in notice["body"] and first["id"] in notice["body"] and second["id"] in notice["body"]
    jobs = rows(api, "SELECT id FROM jobs WHERE bot_id='ops'")
    assert len(jobs) == len(jobs_before) + 1

    # Nothing further pending, and a later message waits while this batch has not started: still one run.
    assert thread_bot_digest.sweep(store) == 0
    later = say(api, first["id"], "Secret number 44")
    assert thread_bot_digest.sweep(store) == 0
    assert delivery(api, later["id"], "bot:ops")["state"] == "pending"


def test_a_digest_delivery_the_bot_can_no_longer_read_goes_moot_and_a_quiet_run_writes_nothing(api):
    store = api.app.state.store
    thread = new_thread(api, members=("human:ben", "bot:ops"))
    on_digest(api, "bot:ops", thread["id"])
    message = say(api, thread["id"], "Numbers are in")
    assert delivery(api, message["id"], "bot:ops")["state"] == "pending"
    with store.transaction() as c:
        c.execute("DELETE FROM thread_members WHERE thread_id=? AND actor='bot:ops'", (thread["id"],))
    before = rows(api, "SELECT COUNT(*) AS n FROM messages")[0]["n"]
    assert thread_bot_digest.sweep(store) == 0
    assert delivery(api, message["id"], "bot:ops")["state"] == "moot"
    assert rows(api, "SELECT COUNT(*) AS n FROM messages")[0]["n"] == before

    events = rows(api, "SELECT COUNT(*) AS n FROM events")[0]["n"]
    assert thread_bot_digest.sweep(store) == 0
    assert rows(api, "SELECT COUNT(*) AS n FROM events")[0]["n"] == events


def test_a_paused_digest_bot_keeps_its_deliveries_and_a_mention_still_wakes_it_at_once(api):
    store = api.app.state.store
    thread = new_thread(api, audience="company")
    on_digest(api, "bot:ops", thread["id"])
    named = say(api, thread["id"], "@ops now please")
    assert delivery(api, named["id"], "bot:ops")["mode"] == "queue"
    message = say(api, thread["id"], "Numbers are in")
    with store.transaction() as c:
        c.execute("UPDATE bots SET state='paused' WHERE slug='ops'")
    assert thread_bot_digest.sweep(store) == 0
    assert delivery(api, message["id"], "bot:ops")["state"] == "pending"


def test_the_run_a_digest_notice_starts_reads_only_the_threads_the_bot_is_still_in(api):
    store = api.app.state.store
    kept = new_thread(api, members=("human:ben", "bot:ops"), title="Kept")
    lost = new_thread(api, members=("human:ben", "bot:ops"), title="Lost")
    for thread in (kept, lost):
        on_digest(api, "bot:ops", thread["id"])
        say(api, thread["id"], "Numbers are in")
    assert thread_bot_digest.sweep(store) == 1
    notice = rows(
        api,
        "SELECT * FROM messages WHERE sender_id=? AND recipient_id='bot:ops' AND json_extract(refs,'$.wake')=?",
        H.TICO_ACTOR,
        thread_bot_digest.WAKE,
    )[0]
    with store.transaction() as c:
        c.execute("DELETE FROM thread_members WHERE thread_id=? AND actor='bot:ops'", (lost["id"],))
        c.execute("PRAGMA defer_foreign_keys=ON")
        thread_bot_digest.grant(c, "att-digest", notice)
        granted = [
            r[0] for r in c.execute("SELECT conversation_id FROM attempt_conversations WHERE attempt_id='att-digest'")
        ]
        assert granted == [kept["id"]]
        c.execute("DELETE FROM attempt_conversations WHERE attempt_id='att-digest'")


# ----------------------------------------------------------------------------- what never wakes (22)
def test_an_import_a_replay_or_a_bots_own_message_never_starts_its_run_even_addressed_to_it(api):
    store = api.app.state.store
    for refs in ({"import": True}, {"replay": True}, {"origin": {"actor": "bot:ops", "id": "x@peer"}}):
        with store.transaction() as c:
            direct = threads.dm(c, "human:ana", ["bot:ops"])
            message = H.say(c, "human:ana", "bot:ops", "Coming back", conversation_id=direct["id"], refs=refs)
        assert rows(api, "SELECT 1 FROM jobs WHERE message_id=?", message["id"]) == [], refs
        assert delivery(api, message["id"], "bot:ops")["mode"] == "none", refs
        assert (
            rows(
                api,
                "SELECT 1 FROM messages WHERE sender_id=? AND json_extract(refs,'$.carries')=?",
                H.TICO_ACTOR,
                message["id"],
            )
            == []
        ), refs


def test_a_bots_own_message_coming_back_does_not_reach_its_digest_or_its_mention(api):
    store = api.app.state.store
    thread = new_thread(api, audience="company")
    on_digest(api, "bot:ops", thread["id"])
    with store.transaction() as c:
        message = threads.post(
            c, "human:ana", thread["id"], "Back from @ops", refs={"origin": {"actor": "bot:ops", "id": "x@peer"}}
        )
    assert delivery(api, message["id"], "bot:ops") is None


def test_the_same_origin_still_wakes_another_bot(api):
    with api.app.state.store.transaction() as c:
        direct = threads.dm(c, "human:ana", ["bot:cpo"])
        message = H.say(
            c,
            "human:ana",
            "bot:cpo",
            "From ops",
            conversation_id=direct["id"],
            refs={"origin": {"actor": "bot:ops", "id": "x@peer"}},
        )
    assert rows(api, "SELECT 1 FROM jobs WHERE message_id=?", message["id"])


# ----------------------------------------------------------------------------- what a join leaves unread (24)
def viewer_of(api, c, token):
    return threads.viewer(api.app.state.auth, api.app.state.settings.test_identities[token])


def me(api, thread_id, token):
    response = api.get(f"/api/v2/threads/{thread_id}", headers=headers(token))
    assert response.status_code == 200, response.text
    return response.json()["me"]


def test_a_join_leaves_old_sub_thread_messages_read_and_a_reader_keeps_what_it_has_not_read(api):
    thread = new_thread(api, members=("human:ben",))
    root_message = say(api, thread["id"], "Top")
    reply = say(api, thread["id"], "In the sub-thread", parent=root_message["id"])
    sub = reply["conversation_id"]
    assert me(api, sub, "ben-test")["unread"] == 1
    for actor in ("human:cara", "human:ben"):
        added = api.post(f"/api/v2/threads/{thread['id']}/members", json={"actor": actor}, headers=headers())
        assert added.status_code == 200, added.text
    assert me(api, sub, "cara-test")["unread"] == 0
    row = follower(api, sub, "human:cara")
    assert row["following"] == 0  # a read mark, not a follow
    assert me(api, sub, "ben-test")["unread"] == 1
    say(api, thread["id"], "New", parent=root_message["id"])
    assert me(api, sub, "cara-test")["unread"] == 1


def test_a_groups_people_join_with_it_by_their_own_read_marks(api, monkeypatch):
    from backend import teammate_access

    monkeypatch.setattr(teammate_access, "group_member_actors", lambda c, group: {"human:cara", "human:ben"})
    thread = new_thread(api, members=("human:ben",))
    say(api, thread["id"], "Before the group")
    with api.app.state.store.transaction() as c:
        joining = threads._newly_reading(c, threads.thread_row(c, thread["id"]), "group:design")
    assert joining == ["human:cara"]


def sidebar_row(api, thread_id, token="ben-test"):
    return next(
        row for row in api.get("/api/v2/threads", headers=headers(token)).json()["threads"] if row["id"] == thread_id
    )


def test_migrated_and_imported_messages_are_never_unread(api):
    store = api.app.state.store
    thread = new_thread(api, members=("human:ben",))
    carried = say(api, thread["id"], "Carried over")
    with store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata VALUES(?,?)",
            (threads.MIGRATION_KEY, json.dumps({"seq": carried["seq"]})),
        )
    assert me(api, thread["id"], "ben-test")["unread"] == 0
    assert sidebar_row(api, thread["id"])["me"]["unread"] == 0, "a root row counts from the same floor as its thread"
    before = rows(api, "SELECT last_unread_seq FROM conversations WHERE id=?", thread["id"])[0]["last_unread_seq"]
    with store.transaction() as c:
        imported = threads.post(c, "human:ana", thread["id"], "Imported", refs={"import": True})
    assert imported["seq"] > carried["seq"]
    assert me(api, thread["id"], "ben-test")["unread"] == 0
    assert (
        rows(api, "SELECT last_unread_seq FROM conversations WHERE id=?", thread["id"])[0]["last_unread_seq"] == before
    )
    assert delivery(api, imported["id"], "human:ben") is None
    say(api, thread["id"], "Live")
    assert me(api, thread["id"], "ben-test")["unread"] == 1
    assert sidebar_row(api, thread["id"])["me"]["unread"] == 1


# ----------------------------------------------------------------------------- edits and mentions (27)
def test_an_edit_that_adds_a_mention_delivers_it_and_the_run_starts_once(api):
    thread = new_thread(api, audience="company")
    message = say(api, thread["id"], "Budget is ready")
    assert delivery(api, message["id"], "human:cara") is None
    edit(api, message["id"], "Budget is ready @cara @ops")
    assert delivery(api, message["id"], "human:cara")["reason"] == "mention"
    woken = delivery(api, message["id"], "bot:ops")
    assert woken["reason"] == "mention" and queued_job(api, woken["carrier_id"]) == "queued"
    assert follower(api, thread["id"], "human:cara")["following"] == 1

    edit(api, message["id"], "Budget is ready, @cara and @ops please")
    assert delivery(api, message["id"], "bot:ops")["carrier_id"] == woken["carrier_id"]
    assert (
        len(rows(api, "SELECT 1 FROM message_deliveries WHERE message_id=? AND recipient='bot:ops'", message["id"]))
        == 1
    )


def test_a_mention_taken_out_stops_its_run_and_put_back_starts_one(api):
    thread = new_thread(api, audience="company")
    message = say(api, thread["id"], "For @ops")
    first = delivery(api, message["id"], "bot:ops")
    edit(api, message["id"], "For nobody")
    assert delivery(api, message["id"], "bot:ops")["state"] == "moot"
    assert queued_job(api, first["carrier_id"]) == "canceled"
    edit(api, message["id"], "For @ops after all")
    again = delivery(api, message["id"], "bot:ops")
    assert again["state"] == "pending" and again["carrier_id"] != first["carrier_id"]
    assert queued_job(api, again["carrier_id"]) == "queued"


def test_an_edit_naming_someone_outside_the_thread_warns_its_author_and_delivers_nothing(api):
    thread = new_thread(api, members=("human:ben",))
    message = say(api, thread["id"], "Numbers")
    edited = edit(api, message["id"], "Numbers for @cara")
    assert [(w["rule"], w["actor"]) for w in edited["warnings"]] == [("mention_outside", "human:cara")]
    assert delivery(api, message["id"], "human:cara") is None


# ----------------------------------------------------------------------------- copies of the words (28)
def test_a_retried_post_after_an_edit_or_a_delete_never_replays_the_old_words(api):
    thread = new_thread(api, audience="company")
    message = say(api, thread["id"], "Old words", key="acme-retry-1")
    edit(api, message["id"], "New words")
    retried = say(api, thread["id"], "Old words", key="acme-retry-1")
    assert retried["id"] == message["id"] and retried["body"] == "New words"
    assert retried["thread_id"] == thread["id"]  # what the route added beside the message stays

    gone = say(api, thread["id"], "Taken back", key="acme-retry-2")
    delete(api, gone["id"])
    response = api.post(
        f"/api/v2/threads/{thread['id']}/messages",
        json={"text": "Taken back"},
        headers=headers("ana-test", "acme-retry-2"),
    )
    assert "Taken back" not in response.text


def test_a_carrier_and_a_note_follow_the_edit_and_go_with_the_delete(api):
    store = api.app.state.store
    thread = new_thread(api, audience="company")
    message = say(api, thread["id"], "Wire 41000 to @ops")
    carrier = delivery(api, message["id"], "bot:ops")["carrier_id"]
    with store.transaction() as c:
        threads._defer_note(c, H.message(c, message["id"]), "bot:cpo")

    edit(api, message["id"], "Wire 42000 to @ops")
    assert "42000" in rows(api, "SELECT body FROM messages WHERE id=?", carrier)[0]["body"]
    assert rows(api, "SELECT body FROM notes WHERE message_id=?", message["id"])[0]["body"] == "Wire 42000 to @ops"

    delete(api, message["id"])
    assert rows(api, "SELECT body FROM messages WHERE id=?", carrier)[0]["body"] == ""
    note = rows(api, "SELECT body, canceled_at FROM notes WHERE message_id=?", message["id"])[0]
    assert note["body"] == "" and note["canceled_at"]
    everywhere = json.dumps(rows(api, "SELECT body FROM message_revisions WHERE message_id=?", message["id"]))
    assert "41000" not in everywhere and "42000" not in everywhere


def test_a_deleted_message_leaves_its_sub_thread_no_title(api):
    thread = new_thread(api, audience="company")
    message = say(api, thread["id"], "Quarterly secret plan")
    reply = say(api, thread["id"], "Noted", parent=message["id"])
    delete(api, message["id"])
    assert rows(api, "SELECT subject FROM conversations WHERE id=?", reply["conversation_id"])[0]["subject"] == ""


# ----------------------------------------------------------------------------- retention (29)
def patch(api, thread_id, body, token="ana-test"):
    return api.patch(f"/api/v2/threads/{thread_id}", json=body, headers=headers(token))


def age(api, thread_id, created="2020-01-01T00:00:00Z"):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET created_at=? WHERE conversation_id=? AND seq IS NOT NULL", (created, thread_id))


def test_only_a_threads_manager_sets_how_long_a_root_keeps_its_messages(api):
    thread = new_thread(api, members=("human:cara",))
    assert patch(api, thread["id"], {"retention_days": 30}, token="cara-test").status_code == 403
    for wrong in (0, -1, threads.RETENTION_MAX_DAYS + 1):
        answer = patch(api, thread["id"], {"retention_days": wrong})
        assert answer.status_code == 422 and "retention" in answer.text
    assert patch(api, thread["id"], {"retention_days": 30}).status_code == 200
    assert api.get(f"/api/v2/threads/{thread['id']}", headers=headers()).json()["retention_days"] == 30
    assert rows(api, "SELECT 1 FROM events WHERE action='thread.retention' AND target=?", thread["id"])

    assert patch(api, thread["id"], {"title": "Renamed"}).status_code == 200
    assert api.get(f"/api/v2/threads/{thread['id']}", headers=headers()).json()["retention_days"] == 30
    assert patch(api, thread["id"], {"retention_days": None}).status_code == 200
    assert api.get(f"/api/v2/threads/{thread['id']}", headers=headers()).json()["retention_days"] is None

    reply = say(api, thread["id"], "Top")
    sub = say(api, thread["id"], "Below", parent=reply["id"])["conversation_id"]
    assert patch(api, sub, {"retention_days": 30}).status_code == 422


def test_a_purge_clears_the_message_and_every_copy_of_its_words_and_leaves_a_tombstone(api):
    store = api.app.state.store
    thread = new_thread(api, audience="company")
    old = say(api, thread["id"], "Zebrawire 41000 for @ops @cara", key="acme-keep-1")
    edit(api, old["id"], "Zebrawire 42000 for @ops @cara")
    below = say(api, thread["id"], "Zebrareply", parent=old["id"])
    carrier = delivery(api, old["id"], "bot:ops")["carrier_id"]
    with store.transaction() as c:
        threads._defer_note(c, H.message(c, old["id"]), "bot:cpo")
        c.execute(
            "INSERT INTO message_reactions(id,message_id,actor,emoji,created_at) VALUES('r1',?,'human:ben','ok',?)",
            (old["id"], H.now()),
        )
    assert patch(api, thread["id"], {"retention_days": 30}).status_code == 200
    age(api, thread["id"])
    age(api, below["conversation_id"])
    fresh = say(api, thread["id"], "Zebrafresh")

    assert thread_retention.sweep(store) == 2
    row = rows(api, "SELECT body, deleted_at, seq FROM messages WHERE id=?", old["id"])[0]
    assert row["body"] == "" and row["deleted_at"] and row["seq"]
    assert rows(api, "SELECT body FROM messages WHERE id=?", below["id"])[0]["body"] == ""
    assert rows(api, "SELECT body FROM messages WHERE id=?", fresh["id"])[0]["body"] == "Zebrafresh"
    revisions = json.dumps(rows(api, "SELECT body FROM message_revisions WHERE message_id=?", old["id"]))
    assert "Zebrawire" not in revisions
    assert rows(api, "SELECT 1 FROM message_mentions WHERE message_id=?", old["id"]) == []
    assert rows(api, "SELECT 1 FROM message_reactions WHERE message_id=?", old["id"]) == []
    assert rows(api, "SELECT body FROM messages WHERE id=?", carrier)[0]["body"] == ""
    assert queued_job(api, carrier) == "canceled"
    assert rows(api, "SELECT body FROM notes WHERE message_id=?", old["id"])[0]["body"] == ""
    assert rows(api, "SELECT subject FROM conversations WHERE id=?", below["conversation_id"])[0]["subject"] == ""

    hits = api.get("/api/v2/threads/search", params={"q": "Zebrawire"}, headers=headers()).json()["hits"]
    assert hits == []
    assert api.get("/api/v2/threads/search", params={"q": "Zebrafresh"}, headers=headers()).json()["hits"]
    retried = api.post(
        f"/api/v2/threads/{thread['id']}/messages", json={"text": "x"}, headers=headers("ana-test", "acme-keep-1")
    )
    assert "Zebrawire" not in retried.text
    assert rows(api, "SELECT 1 FROM events WHERE action='thread.purged' AND target=?", thread["id"])
    assert "Zebrawire" not in json.dumps(rows(api, "SELECT * FROM events WHERE action='thread.purged'"))


def test_a_purge_runs_in_bounded_batches_and_the_next_run_goes_on(api, monkeypatch):
    store = api.app.state.store
    thread = new_thread(api, audience="company")
    for n in range(5):
        say(api, thread["id"], f"Old {n}")
    patch(api, thread["id"], {"retention_days": 1})
    age(api, thread["id"])
    monkeypatch.setattr(thread_retention, "BATCH", 2)
    monkeypatch.setattr(thread_retention, "MAX_BATCHES", 1)
    assert thread_retention.sweep(store) == 2
    assert len(rows(api, "SELECT 1 FROM messages WHERE conversation_id=? AND deleted_at IS NULL", thread["id"])) == 3
    assert thread_retention.sweep(store) == 2
    assert thread_retention.sweep(store) == 1
    events = rows(api, "SELECT COUNT(*) AS n FROM events")[0]["n"]
    assert thread_retention.sweep(store) == 0
    assert (
        rows(api, "SELECT COUNT(*) AS n FROM events")[0]["n"] == events
    )  # a run with nothing past its time writes nothing


def test_a_busy_root_never_keeps_later_roots_waiting_run_after_run(api, monkeypatch):
    store, after = api.app.state.store, {"root": ""}  # one worker's cursor, run after run
    monkeypatch.setattr(thread_retention, "BATCH", 2)
    monkeypatch.setattr(thread_retention, "MAX_BATCHES", 1)
    busy, *quiet = sorted((new_thread(api, audience="company")["id"] for _ in range(3)))
    for n in range(12):
        say(api, busy, f"Busy {n}")
    for thread_id in quiet:
        say(api, thread_id, "Quiet")
    for thread_id in (busy, *quiet):
        patch(api, thread_id, {"retention_days": 1})
        age(api, thread_id)
    for _ in range(3):  # the busy root still has a backlog after every run
        thread_retention.sweep(store, after=after)
    for thread_id in quiet:
        assert rows(api, "SELECT 1 FROM messages WHERE conversation_id=? AND deleted_at IS NULL", thread_id) == []
    # the busy root took its batch too, and keeps the rest for its next turn
    assert len(rows(api, "SELECT 1 FROM messages WHERE conversation_id=? AND deleted_at IS NULL", busy)) == 10


def old_messages(api, roots, n):
    """`n` messages past a day in each of `roots`, each root keeping a day."""
    for thread_id in roots:
        for i in range(n):
            say(api, thread_id, f"Old {i}")
        patch(api, thread_id, {"retention_days": 1})
        age(api, thread_id)


def kept(api, thread_id):
    return len(rows(api, "SELECT 1 FROM messages WHERE conversation_id=? AND deleted_at IS NULL", thread_id))


def test_the_retention_worker_runs_every_fifteen_minutes_from_its_last_start(api):
    # Its own loop (backend/loops.py) looks every 10 s, as the scheduler's beat did; a run starts once 15 minutes have
    # passed since the last one started (Automations > Routines' record), as the scheduler's fixed-cadence jobs do.
    store = api.app.state.store
    worker = thread_retention.Retention(store)
    periodic = worker.periodic()
    assert (periodic.name, periodic.interval(), periodic.wait_first) == ("thread_retention", 10, False)
    (thread_id,) = [new_thread(api, audience="company")["id"]]
    old_messages(api, [thread_id], 2)
    worker.one_pass()
    assert kept(api, thread_id) == 0
    with store.read() as c:
        started = SR.last_started(c, ["thread_retention"])["thread_retention"]
    old_messages(api, [thread_id], 1)
    worker.one_pass(at=started + timedelta(minutes=14, seconds=59))
    assert kept(api, thread_id) == 1, "not due yet"
    worker.one_pass(at=started + timedelta(minutes=15))
    assert kept(api, thread_id) == 0
    assert worker.take_failures() == []


def test_each_apps_retention_worker_keeps_its_own_cursor(api, monkeypatch):
    # One app's worker stopping part way through the roots never makes another's start after that root.
    store = api.app.state.store
    monkeypatch.setattr(thread_retention, "BATCH", 2)
    monkeypatch.setattr(thread_retention, "MAX_BATCHES", 1)
    first, second = sorted(new_thread(api, audience="company")["id"] for _ in range(2))
    old_messages(api, [first], 4)
    old_messages(api, [second], 2)
    one, other = thread_retention.Retention(store), thread_retention.Retention(store)
    one.one_pass()
    assert (kept(api, first), kept(api, second), one.after) == (2, 2, {"root": first})
    other.one_pass(at=datetime.now(timezone.utc) + timedelta(minutes=15))
    assert (kept(api, first), kept(api, second)) == (0, 2), "the other worker began at the first root"
    assert other.after == {"root": first} and one.after == {"root": first}


def test_a_failed_retention_run_is_recorded_and_goes_on_the_schedulers_health_row(api):
    from backend.scheduler import Scheduler

    store = api.app.state.store
    worker = thread_retention.Retention(store)
    with store.transaction() as c:
        c.execute("ALTER TABLE conversations RENAME TO gone_conversations")
    try:
        worker.one_pass()
    finally:
        with store.transaction() as c:
            c.execute("ALTER TABLE gone_conversations RENAME TO conversations")
    with store.read() as c:
        failed = c.execute("SELECT result FROM system_runs WHERE job='thread_retention' AND ok=0").fetchall()
    assert len(failed) == 1, "Automations > Routines shows the failed run"
    scheduler = Scheduler(store, api.app.state.execution)
    scheduler.retention = worker
    scheduler.tick()
    health = json.loads(rows(api, "SELECT detail FROM service_health WHERE service='scheduler'")[0]["detail"])
    assert {"helper": "OperationalError"} in health["failures"]
    assert worker.take_failures() == [], "each failure goes on one row"


def test_a_purge_sends_no_tombstone_and_nothing_not_yet_sent_to_an_outside_destination(api):
    store = api.app.state.store
    thread = new_thread(api, audience="company")
    sent, waiting = say(api, thread["id"], "Sent already"), say(api, thread["id"], "Not sent yet")
    with store.transaction() as c:
        for message, state, delivered in ((sent, "delivered", H.now()), (waiting, "pending", None)):
            c.execute(
                "INSERT INTO message_deliveries(id,message_id,thread_id,root_id,recipient,mode,reason,state,revision,"
                "delivered_at,created_at,updated_at) VALUES(?,?,?,?,'slack:acme','none','outside',?,0,?,?,?)",
                ("d-" + message["id"], message["id"], thread["id"], thread["id"], state, delivered, H.now(), H.now()),
            )
    patch(api, thread["id"], {"retention_days": 1})
    age(api, thread["id"])
    assert thread_retention.sweep(store) == 2
    assert delivery(api, sent["id"], "slack:acme")["state"] == "delivered"
    assert delivery(api, waiting["id"], "slack:acme")["state"] == "moot"


def test_retention_is_set_from_the_cli_and_the_tool(monkeypatch):
    from clients import cli_spec, hubcli, hubtools

    calls = []

    class Api:
        def patch(self, path, body, key=None):
            calls.append((path, body))
            return {}

    hubtools.BY_NAME["tico_thread_update"]["fn"](Api(), {"thread": "t1", "retention_days": 30})
    hubtools.BY_NAME["tico_thread_update"]["fn"](Api(), {"thread": "t1", "retention_days": None})
    hubtools.BY_NAME["tico_thread_update"]["fn"](Api(), {"thread": "t1", "title": "Plan"})
    assert [body for _, body in calls] == [{"retention_days": 30}, {"retention_days": None}, {"title": "Plan"}]

    parser = hubcli.build_parser() if hasattr(hubcli, "build_parser") else hubcli.parser()
    calls.clear()
    for line in (["thread", "update", "t1", "--keep-days", "14"], ["thread", "update", "t1", "--keep-forever"]):
        args = parser.parse_args(line)
        cli_spec.of(args).call(Api(), args)
    assert [body for _, body in calls] == [{"retention_days": 14}, {"retention_days": None}]


# ----------------------------------------------------------------------------- webhooks (50)
@pytest.fixture
def published(monkeypatch):
    from backend import webhooks

    seen = []
    monkeypatch.setattr(webhooks, "publish", lambda c, type_, subject, data, actor, **kw: seen.append((type_, subject)))
    return seen


def test_a_legacy_write_publishes_one_message_created_as_a_thread_post_does(api, published):
    store = api.app.state.store
    thread = new_thread(api, audience="company")
    published.clear()
    posted = say(api, thread["id"], "For @ops")
    assert [e for e in published if e[0] == "message.created"] == [
        ("message.created", posted["id"])
    ]  # the carrier adds none
    published.clear()
    with store.transaction() as c:
        legacy = H.say(c, "human:ana", "bot:cpo", "Direct word", conversation_id=thread["id"])
    assert [e for e in published if e[0] == "message.created"] == [("message.created", legacy["id"])]


def test_a_home_made_on_first_use_publishes_thread_created_once(api, published):
    with api.app.state.store.transaction() as c:
        home = threads.home(c, "bot:ops", create=True)
        threads.home(c, "bot:ops", create=True)
    assert [e for e in published if e[0] == "thread.created"] == [("thread.created", home["id"])]


# ----------------------------------------------------------------------------- loop guard: wakes go by themselves (§4.5)
def capped_thread(api, monkeypatch, rounds=4, limit=2):
    """A thread where bots have used up an hour's wakes: `limit` went, the rest are capped."""
    from backend import rules

    monkeypatch.setattr(threads, "LOOP_GUARD_PER_HOUR", limit)
    # Bot-to-bot messages wake (no `bot_to_bot` wait), so each would start a run.
    monkeypatch.setattr(rules, "bot_to_bot_decision", lambda *a, **k: None)
    monkeypatch.setattr(rules, "judge", lambda *a, **k: None)
    thread = new_thread(api, audience="company")
    posted = [bot_post(api, "bot:assistant", thread["id"], f"@ops round {n}") for n in range(rounds)]
    assert [delivery(api, m["id"], "bot:ops")["state"] for m in posted[limit:]] == ["capped"] * (rounds - limit)
    return thread, posted


def hour_passes(api, thread_id):
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE message_deliveries SET created_at='2020-01-01T00:00:00Z' WHERE root_id=? AND state<>'capped'",
            (thread_id,),
        )


def test_a_capped_wake_goes_by_itself_when_the_hour_reopens_with_no_new_post(api, monkeypatch):
    store = api.app.state.store
    thread, posted = capped_thread(api, monkeypatch, rounds=3)
    assert threads.reopen_due(store) == 0  # the hour is still full
    assert delivery(api, posted[2]["id"], "bot:ops")["state"] == "capped"
    said = rows(api, "SELECT COUNT(*) AS n FROM messages WHERE conversation_id=? AND seq IS NOT NULL", thread["id"])

    hour_passes(api, thread["id"])
    assert threads.reopen_due(store) == 1
    resumed = delivery(api, posted[2]["id"], "bot:ops")
    assert resumed["state"] == "pending" and queued_job(api, resumed["carrier_id"]) == "queued"
    assert (
        rows(api, "SELECT COUNT(*) AS n FROM messages WHERE conversation_id=? AND seq IS NOT NULL", thread["id"])
        == said
    )
    assert rows(api, "SELECT 1 FROM events WHERE action='thread.resumed' AND target=?", thread["id"])
    assert threads.reopen_due(store) == 0


def test_a_backlog_goes_at_the_guards_rate_and_not_all_at_once(api, monkeypatch):
    store = api.app.state.store
    thread, posted = capped_thread(api, monkeypatch, rounds=7)
    state = lambda: [delivery(api, m["id"], "bot:ops")["state"] for m in posted[2:]]  # noqa: E731
    hour_passes(api, thread["id"])
    assert threads.reopen_due(store) == 2
    assert threads.reopen_due(store) == 0  # what just went counts in the hour, however old it was when capped
    assert state() == ["pending", "pending", "capped", "capped", "capped"]
    hour_passes(api, thread["id"])
    assert threads.reopen_due(store) == 2
    assert state() == ["pending", "pending", "pending", "pending", "capped"]


def test_a_person_posting_still_lets_every_capped_wake_go(api, monkeypatch):
    thread, posted = capped_thread(api, monkeypatch, rounds=5)
    say(api, thread["id"], "Carry on")
    assert {delivery(api, m["id"], "bot:ops")["state"] for m in posted} == {"pending"}


def test_the_twentieth_bot_wake_passes_and_a_recent_human_post_opens_the_guard(api, monkeypatch):
    assert threads.LOOP_GUARD_PER_HOUR == 20
    thread, posted = capped_thread(api, monkeypatch, rounds=21, limit=20)
    assert delivery(api, posted[19]["id"], "bot:ops")["state"] == "pending"
    say(api, thread["id"], "Carry on")
    fresh = bot_post(api, "bot:assistant", thread["id"], "@ops another step")
    assert delivery(api, fresh["id"], "bot:ops")["state"] == "pending"
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE messages SET created_at='2020-01-01T00:00:00Z' WHERE conversation_id=? AND sender_id='human:ana'",
            (thread["id"],),
        )
    next_post = bot_post(api, "bot:assistant", thread["id"], "@ops next step")
    assert delivery(api, next_post["id"], "bot:ops")["state"] == "capped"


def test_the_schedulers_own_tick_lets_a_capped_wake_go(api, monkeypatch):
    from backend.scheduler import Scheduler

    store = api.app.state.store
    thread, posted = capped_thread(api, monkeypatch, rounds=3)
    hour_passes(api, thread["id"])
    Scheduler(store, api.app.state.execution).tick()
    assert delivery(api, posted[2]["id"], "bot:ops")["state"] == "pending"


def test_with_nothing_capped_the_pass_takes_no_write(api, monkeypatch):
    store = api.app.state.store
    real, me, wrote = store.transaction, threading.get_ident(), []

    # Only this thread's writes count: the app's own workers keep writing meanwhile, and failing them inside their
    # loop (pytest.fail is a BaseException) killed one, so teardown waited 300 s for it.
    def transaction(*a, **k):
        if threading.get_ident() == me:
            wrote.append(a)
        return real(*a, **k)

    monkeypatch.setattr(store, "transaction", transaction)
    assert threads.reopen_due(store) == 0
    monkeypatch.undo()
    assert wrote == [], "no write with nothing capped"


# ----------------------------------------------------------------------------- thread.created, from every route
@pytest.fixture
def told(monkeypatch):
    from backend import webhooks

    seen = []
    monkeypatch.setattr(
        webhooks, "publish", lambda c, type_, subject, data, actor, **kw: seen.append((type_, subject, data))
    )
    return lambda subject: [data for type_, id_, data in seen if type_ == "thread.created" and id_ == subject]


def rule(api, owner="person:ana", token="ana-test", bot="ops"):
    step = {"id": "tell", "type": "action", "do": "wake_bot", "args": {"bot": bot, "text": "{{event.subject}}"}}
    answer = post(
        api,
        "automations",
        {
            "name": "New threads",
            "owner": owner,
            "steps": [step],
            "trigger": {"type": "event", "name": "thread.created"},
        },
        token=token,
    )
    return answer["id"]


def heard(api, automation_id):
    return [
        json.loads(r["saved_state"])["payload"]["event"]
        for r in rows(api, "SELECT saved_state FROM automation_runs WHERE automation_id=?", automation_id)
    ]


def test_a_rule_hears_one_event_of_one_shape_from_the_new_route_and_the_legacy_one(api, told):
    aid = rule(api)
    made = new_thread(api, title="By the new route")
    answer = api.post(
        "/api/v2/conversations",
        json={"participants": ["human:ben", "bot:ops", "bot:cpo"], "kind": "chat", "subject": "By the old route"},
        headers=headers(),
    )
    assert answer.status_code == 200, answer.text
    legacy = answer.json()

    new_event, old_event = told(made["id"]), told(legacy["id"])
    assert len(new_event) == 1 and len(old_event) == 1
    assert set(new_event[0]) == set(old_event[0])
    assert new_event[0]["audience"] == "members" and old_event[0]["audience"] == "personal"
    assert old_event[0]["title"] == "By the old route" and old_event[0]["root_id"] == legacy["id"]
    assert sorted(e["subject"] for e in heard(api, aid)) == sorted([made["id"], legacy["id"]])
    assert {e["data"]["audience"] for e in heard(api, aid)} == {"members", "personal"}


def test_a_rule_hears_of_a_home_a_dm_a_sub_thread_and_a_task_room_once_each(api, told):
    store = api.app.state.store
    aid = rule(api)
    thread = new_thread(api, audience="company")
    sub = say(api, thread["id"], "Below", parent=say(api, thread["id"], "Top")["id"])["conversation_id"]
    with store.transaction() as c:
        home = threads.home(c, "bot:ops", create=True)
    task = post(api, "tasks", {"title": "Acme order", "body": "Ship it", "owner": "ops"})
    room = task.get("conversation_id") or task["task"]["conversation_id"]

    assert told(sub)[0]["audience"] == "company" and told(sub)[0]["parent_id"] == thread["id"]
    assert told(home["id"])[0]["audience"] == "home" and told(home["id"])[0]["owner_id"] == "bot:ops"
    assert [e["audience"] for e in told(room)] == ["task"]  # who reads it is settled before it is announced
    subjects = [e["subject"] for e in heard(api, aid)]
    assert sorted(subjects) == sorted([thread["id"], sub, home["id"], room])


def test_a_rule_hears_only_of_a_thread_its_owner_reads(api, told):
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='finance'")
    aid = rule(api, owner="person:cara", token="cara-test", bot="finance")
    private = new_thread(api, members=("human:ben",), title="Pay review")
    open_one = new_thread(api, audience="company")
    assert told(private["id"])  # an endpoint's own check decides for a webhook; this one is the rule's
    assert [e["subject"] for e in heard(api, aid)] == [open_one["id"]]
    with store.read() as c:
        assert not thread_webhooks._owner_reads(c, "group:acme", private["id"], {"audience": "members"})
        assert thread_webhooks._owner_reads(c, "group:acme", open_one["id"], {"audience": "company"})


# ----------------------------------------------------------------------------- retention takes a message's files
def keep_30_days(api, thread_id):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET retention_days=30 WHERE id=?", (thread_id,))


def attach(api, thread_id, text="See the budget", body=b"line items"):
    sent = api.post(
        f"/api/v2/uploads/threads/{thread_id}/messages",
        data={"text": text},
        files={"files": ("budget.txt", body, "text/plain")},
        headers=headers("ana-test"),
    )
    assert sent.status_code == 200, sent.text
    return sent.json()["message"]


def fetch(api, blob_id):
    return api.get(f"/api/v2/files/{blob_id}", headers=headers("ana-test")).status_code


def purge(api, thread_id):
    keep_30_days(api, thread_id)
    age(api, thread_id)
    return thread_retention.sweep(api.app.state.store)


def blob_gone(api, blob_id):
    return not rows(api, "SELECT 1 FROM blobs WHERE id=?", blob_id)


def test_a_purge_removes_a_file_nothing_else_holds_row_and_bytes(api, monkeypatch):
    from backend import blobs

    monkeypatch.setattr(blobs, "FRESH_SECONDS", 0)
    thread = new_thread(api, audience="company")
    message = attach(api, thread["id"])
    blob = message["refs"]["attachments"][0]["id"]
    digest = rows(api, "SELECT digest FROM blobs WHERE id=?", blob)[0]["digest"]
    assert fetch(api, blob) == 200

    assert purge(api, thread["id"]) == 1
    assert blob_gone(api, blob) and fetch(api, blob) == 404
    assert rows(api, "SELECT 1 FROM message_assets WHERE message_id=?", message["id"]) == []
    assert rows(api, "SELECT 1 FROM blob_purges WHERE digest=?", digest)
    assert file_library.drain(api.app.state.store, api.app.state.blobs) == 1
    assert rows(api, "SELECT 1 FROM blob_purges WHERE digest=?", digest) == []


def test_a_purge_takes_a_chat_uploads_library_copy_with_it(api):
    sent = api.post(
        "/api/v2/uploads/chat/ops",
        data={"text": "Here it is"},
        files={"files": ("budget.txt", b"chat items", "text/plain")},
        headers=headers("ana-test"),
    )
    assert sent.status_code == 200, sent.text
    message = sent.json().get("message") or sent.json()
    item = message["refs"]["attachments"][0]
    purge(api, message["conversation_id"])
    assert blob_gone(api, item["id"])
    copy = rows(api, "SELECT state, identity FROM bot_files WHERE id=?", item["file_id"])[0]
    assert copy["state"] == "deleted" and copy["identity"] == "deleted:" + item["file_id"]


def test_a_purge_leaves_a_file_another_message_or_a_task_still_holds(api):
    thread, other = new_thread(api, audience="company"), new_thread(api, audience="company", title="Other")
    blob = attach(api, thread["id"])["refs"]["attachments"][0]["id"]
    later = say(api, other["id"], "Same file")
    task = post(api, "tasks", {"title": "Acme order", "body": "Ship it", "owner": "ops"})
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO message_assets VALUES(?,?)", (later["id"], blob))
        c.execute("INSERT INTO task_assets VALUES(?,?)", (task.get("id") or task["task"]["id"], blob))
    purge(api, thread["id"])
    assert not blob_gone(api, blob)
    assert rows(api, "SELECT 1 FROM message_assets WHERE message_id=? AND blob_id=?", later["id"], blob)

    purge(api, other["id"])  # the message's hold has gone, the task's stays
    assert not blob_gone(api, blob) and rows(api, "SELECT 1 FROM task_assets WHERE blob_id=?", blob)


def test_a_purge_leaves_a_file_someone_keeps_in_the_library(api):
    sent = api.post(
        "/api/v2/uploads/chat/ops",
        data={"text": "Here it is"},
        files={"files": ("budget.txt", b"kept items", "text/plain")},
        headers=headers("ana-test"),
    )
    message = sent.json().get("message") or sent.json()
    item = message["refs"]["attachments"][0]
    with api.app.state.store.transaction() as c:  # the file is someone's now, no longer this attachment's copy
        c.execute("UPDATE bot_files SET identity='acme-budget' WHERE id=?", (item["file_id"],))
    purge(api, message["conversation_id"])
    assert not blob_gone(api, item["id"])
    assert rows(api, "SELECT state FROM bot_files WHERE id=?", item["file_id"])[0]["state"] != "deleted"
