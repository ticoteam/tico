"""What finding a reader's unread posts costs a list, with every answer held to the rule of what is unread. Ben is the
reader; Ana, Cara and two bots write to him."""

import json
from contextlib import contextmanager

import pytest

from backend import inbox_threads, read_cache, thread_rail, threads
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import get, setup_attempt
from backend.tests.helpers.statement_scope import measuring, recorder
from backend.tests.helpers.thread_seed import members_thread, say
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 - fixture for actor ids

ANA, BEN, CARA, OPS, FINANCE = "human:ana", "human:ben", "human:cara", "bot:ops", "bot:finance"
WHO = Identity(BEN, "human", "ben@acme.example")
WALK = (
    "FROM message_deliveries d INDEXED BY message_deliveries_recipient CROSS JOIN messages m ON m.id=d.message_id CROSS"
)


class Work:
    def __init__(self):
        self.sql, self.steps = [], 0

    def count(self, text):
        return sum(text in q for q in self.sql)


@contextmanager
def work(c, label):
    """The statements the block runs on this connection, and SQLite's steps, to the nearest 100."""
    done = Work()

    def tick():
        done.steps += 100

    c.set_trace_callback(recorder(done.sql))
    c.set_progress_handler(tick, 100)
    try:
        with measuring(done.sql):
            yield done
    finally:
        c.set_progress_handler(None, 0)
        c.set_trace_callback(None)
    print(f"{label}: SQL={len(done.sql)} unread={done.count('unread AS')} walks={done.count(WALK)} steps~{done.steps}")


def deliver(c, mid, reason):
    """A bot's post delivered to Ben: the hub stops delivering a bot's after a few in a row."""
    c.execute(
        "INSERT INTO message_deliveries(id,message_id,recipient,thread_id,mode,reason,state,created_at,"
        "updated_at) SELECT id||'-ben',id,?,conversation_id,'none',?,'pending',created_at,created_at FROM messages "
        "WHERE id=? ON CONFLICT(message_id,recipient) DO NOTHING",
        (BEN, reason, mid),
    )
    c.execute(
        "UPDATE conversations SET last_unread_seq=MAX(last_unread_seq,(SELECT seq FROM messages WHERE id=?)) "
        "WHERE id=(SELECT conversation_id FROM messages WHERE id=?)",
        (mid, mid),
    )


def followed(api, title, *posts, bot=FINANCE):
    """A company thread Ben follows, where a bot writes."""
    with api.app.state.store.transaction() as c:
        root = threads.create(c, ANA, audience="company", title=title)["id"]
        threads.follow(c, threads.actor_viewer(c, BEN), root)
        for text in posts:
            deliver(c, threads.post(c, bot, root, text)["id"], "mention" if "@ben" in text else "follower")
    return root


def rows_of(c, query):
    return sorted(tuple(r) for r in c.execute(*query))


def by_the_rule(c, roots):
    """{message id: its thread} of what is unread for Ben, one message at a time, from `threads.unread_message_sql`."""
    found = {}
    for thread, mark in c.execute(
        "SELECT s.id, COALESCE(f.last_read_seq,0) FROM conversations s LEFT JOIN thread_followers f ON f.thread_id=s.id "
        "AND f.actor=? WHERE s.root_id IN (SELECT value FROM json_each(?)) AND s.closed_at IS NULL "
        "AND s.archived_at IS NULL",
        (BEN, json.dumps(roots)),
    ).fetchall():
        sql = f"SELECT m.id FROM messages m WHERE m.conversation_id=? AND m.seq>? AND {threads.unread_message_sql()}"
        found |= {r[0]: thread for r in c.execute(sql, (thread, mark, BEN, BEN))}
    return found


# ---------------------------------------------------------------- a busy thread, and a reader with many deliveries
def mixed(api, noise):
    """Two threads of Ben's and a branch, with every kind of post a bot or a person leaves there, `noise` bot posts
    delivered to nobody, and deliveries whose copy of the thread is missing, another thread's or left by a move."""
    busy = members_thread(api, (ANA, BEN, OPS), title="Busy")
    side = members_thread(api, (ANA, BEN, OPS), title="Side")
    with api.app.state.store.transaction() as c:

        def post(text, thread=busy, actor=OPS, **kw):
            made = threads.post(c, actor, thread, text, **kw)
            if text.startswith("@ben"):
                deliver(c, made["id"], "mention")
            return made

        def change(name, sets, *args):
            c.execute(f"UPDATE messages SET {sets} WHERE id=?", (*args, ids[name]))

        def delivery(name, sets, *args):
            c.execute(
                f"UPDATE message_deliveries SET {sets} WHERE message_id=? AND recipient=?", (*args, ids[name], BEN)
            )

        own = post("Ben's own", side, BEN)["id"]
        ids = {"own": own, "before": post("@ben already read")["id"]}
        mark = c.execute("SELECT seq FROM messages WHERE id=?", (ids["before"],)).fetchone()[0]
        c.execute("UPDATE thread_followers SET last_read_seq=? WHERE actor=? AND thread_id=?", (mark, BEN, busy))
        c.executemany(
            "INSERT INTO messages(id,conversation_id,sender_id,kind,body,created_at) VALUES (?,?,?,'say','Status',?)",
            [(f"noise-{i}", busy, OPS, H.now()) for i in range(noise)],
        )
        kinds = ("pending", "read", "moot", "restricted", "legacy", "withdrawn", "deleted", "replaced", "imported")
        for name in (*kinds, "no thread", "stale thread", "moved away"):
            ids[name] = post(f"@ben {name}")["id"]
        ids["moved in"] = post("@ben moved in", side)["id"]
        ids["to ana"] = post("@ana only for you")["id"]
        ids["person"] = post("A person's post", actor=ANA)["id"]
        asked = post("A question", actor=ANA)
        branch = threads.sub_thread(c, ANA, asked["id"])["id"]
        ids["branch"] = post("@ben in a branch", branch)["id"]
        ids["last"], ids["side last"] = post("@ben last")["id"], post("@ben last", side)["id"]
        delivery("read", "state='read'")
        delivery("moot", "state='moot'")
        delivery("no thread", "thread_id=NULL")
        delivery("stale thread", "thread_id=?", side)
        change("restricted", "restricted=1")
        change("legacy", "legacy_audience='shared:ops'")
        change("withdrawn", "withdrawn_at=?", H.now())
        change("deleted", "deleted_at=?", H.now())
        change("replaced", "superseded_at=?", H.now())
        change("imported", "refs=?", json.dumps({"import": True}))
        change("moved away", "conversation_id=?", side)
        change("moved in", "conversation_id=?", busy)
    return busy, side, branch, ids


def test_a_busy_threads_undelivered_posts_are_passed_over_from_the_index(api):
    noise = 2500
    busy, side, branch, ids = mixed(api, noise)
    with api.app.state.store.read_transaction() as c:
        v = threads.actor_viewer(c, BEN)
        want = by_the_rule(c, [busy, side])
        walked = {s: rows_of(c, threads._subtree_unread_sql(c, v, [busy, side], senders=s)) for s in (False, True)}
        v._many_deliveries = True
        for senders in (False, True):
            query = threads._subtree_unread_sql(c, v, [busy, side], senders=senders)
            with work(c, f"{noise} undelivered posts, senders={senders}") as done:
                got = rows_of(c, query)
            assert got == walked[senders]
            assert done.steps <= 14 * noise, done.steps
        assert {r[3]: r[1] for r in got} == want
        assert {n: want.get(ids[n]) for n in ("no thread", "stale thread", "moved in", "moved away", "branch")} == {
            "no thread": busy,
            "stale thread": busy,
            "moved in": busy,
            "moved away": side,
            "branch": branch,
        }
        assert {ids[n] for n in ("pending", "restricted", "legacy", "person", "last", "side last")} <= want.keys()
        assert not {ids[n] for n in ("before", "deleted", "to ana", "own")} & want.keys()
        columns = [r[2] for r in c.execute("PRAGMA index_info(messages_thread_seq)")]
        assert columns == ["conversation_id", "seq", "id"], "the probe needs no message's row"


def test_a_reader_with_many_deliveries_gets_the_same_counts_and_lists(api, monkeypatch):
    busy, side, _, _ = mixed(api, 50)

    def read():
        with api.app.state.store.read_transaction() as c:
            v = threads.actor_viewer(c, BEN)
            counts = threads.subtree_summaries(c, v, [busy, side])
            groups = thread_rail._unread_groups(c, v, [busy, side])
        return counts, groups, get(api, "threads/catch-up", "ben-test"), get(api, "threads/catch-up/count", "ben-test")

    few = read()
    assert few[0][busy]["unread"] and few[0][side]["unread"]
    monkeypatch.setattr(threads, "MANY_DELIVERIES", 0)
    assert read() == few


# ---------------------------------------------------------------- a reader with few deliveries
def test_a_snapshot_walks_the_readers_deliveries_once(api, monkeypatch):
    setup_attempt(api, "finance")
    monkeypatch.setattr(thread_rail, "CATCH_UP_BATCH", 3)
    roots = [followed(api, f"Numbers {i}", "Numbers are in.", "And more.") for i in range(12)]
    old = followed(api, "Old news")
    store = api.app.state.store
    with store.transaction() as c:
        c.executemany(
            "INSERT INTO messages(id,conversation_id,sender_id,kind,body,created_at) VALUES (?,?,?,'say','Old',?)",
            [(f"old-{i}", old, FINANCE, H.now()) for i in range(800)],
        )
        c.execute(
            "INSERT INTO message_deliveries(id,message_id,recipient,thread_id,mode,reason,state,created_at,updated_at) "
            "SELECT id,id,?,conversation_id,'none','mention','read',created_at,created_at FROM messages WHERE id LIKE 'old-%'",
            (BEN,),
        )

    def walk(c, v):
        return [(it["row"]["id"], it["new_count"]) for it in thread_rail._walk(c, v, ({}, set(), {}))]

    with store.read() as c:
        apart = walk(c, threads.actor_viewer(c, BEN))
    with store.read_transaction() as c:
        v = threads.actor_viewer(c, BEN)
        # One block: a handler set or cleared on a pooled connection ends what the snapshot kept.
        with work(c, "a walk of 4 batches, then every root again") as done:
            together = walk(c, v)
            counts = {rid: s["unread"] for rid, s in threads.subtree_summaries(c, v, roots).items()}
        assert {rid for rid, _ in together} == set(roots) and together == apart
        assert counts == dict.fromkeys(roots, 2)
        assert done.count("unread AS") == 5 and done.count(WALK) == 1
    with store.read_transaction() as c:
        v = threads.actor_viewer(c, BEN)
        with work(c, "three pages and no walk") as done:
            pages = [threads.subtree_summaries(c, v, roots[at : at + 4]) for at in (0, 4, 8)]
        assert {rid: s["unread"] for page in pages for rid, s in page.items()} == counts
        assert done.count("unread AS") == 3 and done.count(WALK) == 2, "a page alone is one statement"

    kept = ("thread_reads.delivered_unread", BEN)
    with store.transaction() as c:
        v, cara = threads.actor_viewer(c, BEN), threads.actor_viewer(c, CARA)

        def unread(reader, rid):
            return threads.subtree_summaries(c, reader, roots)[rid]["unread"]

        walk(c, v)
        assert kept in read_cache.cache(c) and unread(v, roots[0]) == 2
        deliver(c, threads.post(c, FINANCE, roots[0], "One more.")["id"], "follower")
        assert unread(v, roots[0]) == 3, "a write ends what was kept"
        walk(c, v)
        assert kept in read_cache.cache(c) and unread(v, roots[0]) == 3
        threads.mark_all_read(c, v, roots[0])
        assert unread(v, roots[0]) == 0
        walk(c, v)
        assert kept in read_cache.cache(c) and unread(v, roots[1]) == 2
        # Cara's second ask is answered from what is kept for her, beside Ben's rows and never from them.
        assert [unread(cara, roots[1]) for _ in range(2)] == [0, 0]
        assert {kept, ("thread_reads.delivered_unread", CARA)} <= read_cache.cache(c).keys()
        assert unread(v, roots[1]) == 2


# ---------------------------------------------------------------- who raised a root the walk does not count
def test_the_walks_read_also_says_who_raised_the_roots_it_does_not_count(api, monkeypatch):
    setup_attempt(api, "finance")
    named = [followed(api, f"Named {i}", "@ben please check") for i in range(3)]
    plain = [followed(api, f"Plain {i}", "Numbers are in.") for i in range(3)]
    say(api, named[1], "I looked too.", actor=ANA)
    with api.app.state.store.transaction() as c:
        home = threads.home(c, OPS)["id"]
        asked = threads.post(c, BEN, home, "How is the build?")
        threads.post(c, OPS, home, "Green.", in_reply_to=asked["id"])

    def items(label):
        with api.app.state.store.read_transaction() as c, work(c, label) as done:
            cards, _, _ = inbox_threads.items(c, api.app.state.auth, WHO)
        return {card["thread_id"]: card for card in cards}, done

    cards, done = items("the Inbox")
    assert {rid for rid, card in cards.items() if card.get("_bot") == FINANCE} == {named[0], named[2], *plain}
    assert cards[home]["_bot"] == OPS and not cards[named[1]].get("_bot"), "Ana wrote there too"
    assert done.count("unread AS") == 1, "the roots that name him and the bot's Home come with the counted ones"
    assert done.count(WALK) == 1
    monkeypatch.setattr(thread_rail, "kept_raisers", lambda c, v, keep=False: None)
    apart, done = items("the Inbox reading who raised a root for itself")
    assert apart == cards and done.count("unread AS") == 2


# ---------------------------------------------------------------- the menu's DMs
@pytest.fixture
def dms(api):
    def dm(token, who):
        made = get(api, "threads/dm?with=human:ben", token)["id"]
        say(api, made, "Lunch?", actor=who)
        return made

    out = {"ana": dm("ana-test", ANA), "cara": dm("cara-test", CARA)}
    with api.app.state.store.transaction() as c:
        for tid in out.values():
            threads.mark_all_read(c, threads.actor_viewer(c, BEN), tid)
    return out


def asks(api, monkeypatch):
    """(the DMs the menu dots, the roots whose unread was counted for them, the statements that took)."""
    counted, real = [], threads.subtree_summaries
    with monkeypatch.context() as patched, api.app.state.store.read_transaction() as c:
        patched.setattr(threads, "subtree_summaries", lambda c, v, ids: counted.append(list(ids)) or real(c, v, ids))
        with work(c, "the menu's DMs") as done:
            found = thread_rail.human_dm_asks(c, threads.actor_viewer(c, BEN))
    return {d["id"]: d["with"] for d in found}, counted, done


def test_the_menus_dms_count_only_those_that_may_hold_something_unread(api, monkeypatch, dms):
    found, counted, done = asks(api, monkeypatch)
    assert (found, counted, done.count("unread AS")) == ({}, [], 0), "every DM is read: none is counted"

    with api.app.state.store.transaction() as c:
        first = c.execute("SELECT id FROM messages WHERE conversation_id=?", (dms["ana"],)).fetchone()[0]
        branch = threads.sub_thread(c, ANA, first)["id"]
        gone = threads.post(c, ANA, branch, "Numbers are in")["id"]
        c.execute("UPDATE thread_followers SET notify='muted' WHERE thread_id=? AND actor=?", (dms["ana"], BEN))
    found, counted, _ = asks(api, monkeypatch)
    assert (found, counted) == ({dms["ana"]: ANA}, [[dms["ana"]]]), "muted, and unread only in a branch"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET deleted_at=? WHERE id=?", (H.now(), gone))
    say(api, dms["cara"], "Yes, noon", actor=BEN)
    assert asks(api, monkeypatch)[0] == {}, "a deleted post, and his own"
