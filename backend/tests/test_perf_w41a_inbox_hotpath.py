"""Wave 41A: the Inbox's read asks each question of the database once. Every answer is compared with the one the separate
reads give. Ben is the reader; Ana, Cara and Finance (a bot) write to him."""

from contextlib import contextmanager
import json

import pytest

from backend import inbox, inbox_cache, judge, thread_rail, threads
from backend import inbox_threads as IT
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import get, put, setup_attempt
from backend.tests.helpers.inbox_cache import FakeDecide
from backend.tests.helpers.thread_seed import members_thread, say

BEN, BOT = "human:ben", "bot:finance"
WHO = Identity(BEN, "human", "ben@acme.example")


def room(api, title, text="Any news on the lease?", actor="human:cara"):
    root = members_thread(api, members=(BEN,), title=title)
    say(api, root, text, actor=actor)
    return root


def followed(api, title):
    """A company thread Ben follows, where Finance writes."""
    with api.app.state.store.transaction() as c:
        root = threads.create(c, "human:ana", audience="company", title=title)["id"]
        threads.follow(c, threads.actor_viewer(c, BEN), root)
    say(api, root, "Numbers are in.", actor=BOT)
    return root


# ---------------------------------------------------------------- where a request's time went
def test_a_list_times_its_mail_and_its_wait_for_decide(api, monkeypatch):
    timed = []

    @contextmanager
    def part(name):
        timed.append(name)
        yield

    room(api, "Lease")
    monkeypatch.setattr(judge, "primary_engine", lambda settings, store=None, vault=None: FakeDecide())
    monkeypatch.setattr(api.app.state.store.settings, "rehearsal", False, raising=False)
    monkeypatch.setattr(inbox.flight, "part", part)
    inbox_cache.CACHE.clear()
    try:
        assert [i["title"] for i in get(api, "inbox?lane=threads", token="ben-test")["items"]] == ["Lease"]
        assert "mail_fetch" in timed and "decide_wait" not in timed, "no rules: Decide is not asked"
        put(api, "inbox/rules", {"rules": "Hide digests."}, token="ben-test")
        assert [i["title"] for i in get(api, "inbox?lane=threads", token="ben-test")["items"]] == ["Lease"]
        assert "decide_wait" in timed
    finally:
        assert inbox_cache.idle(10)
        inbox_cache.CACHE.clear()


# ---------------------------------------------------------------- the walk's search for a person's message
def test_the_walk_looks_for_a_persons_message_only_in_roots_nothing_else_settles(api, monkeypatch):
    setup_attempt(api, "finance")
    roots = {
        "plain": room(api, "Plain"),
        "gone": room(api, "Gone"),  # its one message is deleted: it may hold something new, and does not
        "named": room(api, "Named", "@ben any news?"),
        "bot": followed(api, "Finance"),
        "old": room(api, "Old reader"),
        "old_named": room(api, "Old reader, named", "@ben any news?"),
    }
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET deleted_at=? WHERE conversation_id=?", (H.now(), roots["gone"]))
    history = sorted([roots["old"], roots["old_named"]])
    monkeypatch.setattr(threads, "_history_only_roots", lambda c, v: history)
    real, calls = thread_rail._passing, []

    def spy(c, terms, args):
        calls.append((terms, dict(args)))
        return real(c, terms, args)

    monkeypatch.setattr(thread_rail, "_passing", spy)

    def walk(settled=None):
        """(the roots searched for a person's message; those let through; the same from one statement over every root)."""
        calls.clear()
        with api.app.state.store.read_transaction() as c:
            v = threads.actor_viewer(c, BEN)
            list(thread_rail._walk(c, v, thread_rail._flags(c, v), settled=settled))
            (own, args), *rest = calls
            searches = [(terms, json.loads(a["maybe_new"])) for terms, a in rest if ":history" in terms[0]]
            through = next((json.loads(a["maybe_new"]) for terms, a in rest if ":history" not in terms[0]), [])
            for terms, _ in searches:
                new.setdefault("term", terms[0])
            whole = set(json.loads(real(c, [*own, new["term"]], args)))
        return [set(ids) for _, ids in searches], set(through), whole

    new = {}
    listed = {roots[k] for k in ("plain", "named", "bot", "old_named")}
    searched, through, whole = walk()
    assert searched == [{roots["plain"], roots["gone"]}] and through == whole == listed

    searched, through, whole = walk(settled=lambda ids: {roots["named"]})
    assert searched == [{roots["plain"], roots["gone"]}] and through == whole - {roots["named"]}

    searched, through, whole = walk(settled=lambda ids: {roots["plain"], roots["gone"]})
    assert searched == [] and through == whole - {roots["plain"]}, "every root left is already known"

    searched, through, _ = walk(settled=set)
    assert searched == [] and through == set()


# ---------------------------------------------------------------- one read of the unread, one of the newest messages
def read_items(api, *, snapshot=True, **kw):
    """({root id: its card}, the scans of unread messages, the reads of newest messages by seq). Started
    outside a snapshot, the walk keeps nothing for `_raisers`, which then scans the unread for itself (a privacy check
    opens a snapshot part way, so the newest messages are still kept)."""
    ran = []
    store = api.app.state.store
    with store.read_transaction() if snapshot else store.read() as c:
        c.set_trace_callback(ran.append)
        try:
            cards, _, _ = IT.items(c, api.app.state.auth, WHO, **kw)
        finally:
            c.set_trace_callback(None)
    return (
        {card["thread_id"]: card for card in cards},
        sum("WITH unread AS" in sql for sql in ran),
        sum("INDEXED BY messages_seq" in sql for sql in ran),
    )


@pytest.fixture
def lane(api):
    """What the rules on a root's newest message each decide, one root a rule."""
    setup_attempt(api, "finance")
    store = api.app.state.store
    with store.transaction() as c:
        made = H.task_create(c, "human:ana", "Shipped", "Details.", "human:ana", lint=False)
        going = H.task_create(c, "human:ana", "Going", "Details.", "human:ana", lint=False)
        H.task_done(c, "human:ana", made["id"], "Done.", seen_version=H.task(c, made["id"])["version"])
    roots = {
        "person": room(api, "Lease"),
        "bot": followed(api, "Numbers"),
        "notice": followed(api, "Started"),
        "finished": followed(api, "Shipped"),
        "listed": followed(api, "Shipped, in a list"),
        "going": followed(api, "Still going"),
        "mine": followed(api, "Answered"),
        "pinned": followed(api, "Pinned"),
    }
    about = {"finished": {"task": made["id"]}, "listed": {"task_id": [made["id"]]}, "going": {"task": going["id"]}}
    for name, refs in (about | {"pinned": about["finished"]}).items():
        say(api, roots[name], "It is out.", actor=BOT, refs=refs)
    say(api, roots["mine"], "Thanks.", actor=BEN)
    with store.transaction() as c:
        started = {"task": going["id"], "task_started": True, "quiet": True}
        thread = threads.thread_row(c, roots["notice"])
        H._write_message(c, H.TICO_ACTOR, BEN, "Started task: Going", thread, "notice", started, None, None)
    return roots


@pytest.mark.parametrize("count_only", [False, True])
def test_a_batch_reads_its_unread_and_its_newest_messages_once(api, lane, count_only):
    kw = {"pinned": frozenset({lane["pinned"]}), "count_only": count_only}
    cards, unread, newest = read_items(api, **kw)
    assert cards.keys() == {lane[k] for k in ("person", "bot", "going", "mine", "pinned")}
    assert {rid for rid, card in cards.items() if card.get("_mine_last")} == {lane["mine"]}
    assert {rid for rid, card in cards.items() if card.get("_bot") == BOT} == {
        lane[k] for k in ("bot", "going", "mine")
    }
    assert (unread, newest) == (1, 1)
    assert read_items(api, snapshot=False, **kw)[:2] == (cards, 2), "a scan for each gives the same cards"


def test_a_slack_channels_at_and_an_at_outside_the_walk_are_still_read_for_themselves(api):
    """The walk counts nothing in a root that names the reader, so who raised it is read when the Inbox asks."""
    setup_attempt(api, "finance")
    store, now = api.app.state.store, H.now()
    with store.transaction() as c:
        channel = threads.create(c, "human:ana", audience="company", title="#developer")["id"]
        c.execute(
            "INSERT INTO slack_thread_links(id,thread_id,channel_ref,channel_id,channel_name,state,linked_by,"
            "created_at,updated_at) VALUES ('lnk',?,'#developer','C0DEV','developer','active','human:ana',?,?)",
            (channel, now, now),
        )
        c.execute(
            "INSERT OR REPLACE INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
            "VALUES ('fl',?,?,1,'live','manual',?,?)",
            (channel, BEN, now, now),
        )
        task = H.task_create(c, "human:ana", "Budget", "Details.", BEN, lint=False)["conversation_id"]
    asked = say(api, channel, "@ben can you look at the alerts?", actor="human:ana")
    say(api, channel, "Morning all.", actor=BEN)
    say(api, task, "@ben can you approve?", actor=BOT)
    with store.transaction() as c:
        threads.mark_all_read(c, threads.viewer(api.app.state.auth, WHO), task)
        slack_thread = threads.sub_thread(c, "human:ana", asked["id"])["id"]

    cards, unread, _ = read_items(api)
    assert not cards[channel].get("_mine_last"), "his word elsewhere in the channel answers nothing"
    assert cards[task]["_bot"] == BOT
    assert unread == 2, "the channel, which the walk leaves uncounted, and the task thread, which it never reaches"
    say(api, slack_thread, "On it.", actor=BEN)
    cards, _, newest = read_items(api)
    assert cards[channel]["_mine_last"] and cards[channel]["item_version"] == str(asked["seq"])
    assert newest == 3, "the @, the newest of its Slack thread, and the task thread's own newest"
    assert read_items(api, snapshot=False)[0] == cards
