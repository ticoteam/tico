"""Catch up's badge reads little for what it shows: a finished task's thread is brought back by its first post the
reader may read, read oldest first in rounds, never every post since the finish; a root that mentions the reader is an
item whatever is new in it, so the badge never counts it and its page still does; and the migrated Homes holding
shared-room history are found from the index of those messages. Fictional people only: ana (owner), ben and cara."""

from backend import thread_rail, threads
from backend.store import H
from backend.tests.helpers.api import get, headers  # noqa: F401  (the fixture and its helper)
from backend.tests.helpers.thread_rail_batches import EARLIER
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)

LATER = "2001-01-01T00:00:{:02d}Z"  # after the finish, in the order the posts were written


def _finished_with_hidden_posts(api, hidden):
    """A finished task's thread (Ben owns the task) holding, after its finish, `hidden` posts in a sub-thread on Ana's
    private task (Ana reads them, Ben does not) and then one post in the root that both read; every post restricted,
    so each is read whole for its check. The root's id."""
    with api.app.state.store.transaction() as c:
        secret = H.task_create(c, "human:ana", "Private", "Secret", "human:ana", private=True, lint=False)
        task = H.task_create(c, "human:ana", "Finished", "", "human:ben", lint=False)
        [root] = c.execute(
            "SELECT id FROM conversations WHERE task_id=? AND parent_id IS NULL", (task["id"],)
        ).fetchone()
        asked = threads.post(c, "human:ben", root, "Status?")
        H.task_done(c, "human:ana", task["id"], "Done.", seen_version=H.task(c, task["id"])["version"])
        c.execute("UPDATE messages SET created_at=? WHERE id=?", (EARLIER, asked["id"]))
        c.execute("UPDATE history_events SET created_at=? WHERE subject_id=?", (EARLIER, task["id"]))
        side = threads.sub_thread(c, "human:ana", asked["id"])["id"]
        c.execute("UPDATE conversations SET task_id=? WHERE id=?", (secret["id"], side))
        posts = [threads.post(c, "human:ana", side, f"Hidden {n}")["id"] for n in range(hidden)]
        posts.append(threads.post(c, "human:ana", root, "Shown")["id"])
        for n, mid in enumerate(posts):
            c.execute("UPDATE messages SET created_at=?, restricted=1 WHERE id=?", (LATER.format(n), mid))
    return root


def _rounds(api, monkeypatch, actor, root):
    """(whether `root` comes back for `actor` when named, the posts each revival round read, the whole-company answer)."""
    real, reads = threads._revival_checked, []

    def spy(c, v, stored, found):
        stored = list(stored)
        reads.append(len(stored))
        return real(c, v, stored, found)

    monkeypatch.setattr(threads, "_revival_checked", spy)
    with api.app.state.store.read_transaction() as c:
        v = threads.actor_viewer(c, actor)
        named = threads.revived_within(c, v, "r.id=:root", {"root": root})
        reads_named = list(reads)
        whole = threads.revived_roots(c, v)
    return root in named, reads_named, root in whole


def test_a_finished_thread_comes_back_by_its_first_post_the_reader_may_read(api, monkeypatch):
    """Five posts Ben may not read come before the one he may: the revival reads them oldest first in rounds of 1 and 4
    places, then 1 (all that is left), and brings the root back, as the whole-company check does. Ana reads the first
    post, so one round of one post brings it back for her."""
    root = _finished_with_hidden_posts(api, 5)
    assert _rounds(api, monkeypatch, "human:ben", root) == (True, [1, 4, 1], True)
    assert _rounds(api, monkeypatch, "human:ana", root) == (True, [1], True)


def test_a_finished_thread_with_no_post_the_reader_may_read_stays_away(api, monkeypatch):
    """Only hidden posts after the finish: Ben's rounds read each one once, then stop with the root left out."""
    root = _finished_with_hidden_posts(api, 6)
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM messages WHERE conversation_id=? AND created_at=?", (root, LATER.format(6)))
    assert _rounds(api, monkeypatch, "human:ben", root) == (False, [1, 4, 1], False)


def _say(api, thread_id, text):
    response = api.post(f"/api/v2/threads/{thread_id}/messages", json={"text": text}, headers=headers("ana-test"))
    assert response.status_code == 200, response.text


def _members_thread(api, title):
    payload = {"title": title, "audience": "members", "members": ["human:ben", "human:cara"]}
    response = api.post("/api/v2/threads", json=payload, headers=headers("ana-test"))
    assert response.status_code == 200, response.text
    return response.json()["id"]


def test_the_badge_never_counts_a_root_that_mentions_the_reader_and_its_card_still_does(api, monkeypatch):
    """A thread that mentions Ben, with three new messages, and one with news alone: the badge lists both, mention first,
    and counts only the second's new messages; Catch up's card for the first still says three, exactly, and the rail
    and the count route agree."""
    asked, news = _members_thread(api, "Ask"), _members_thread(api, "News")
    _say(api, news, "Numbers are in")
    for text in ("First", "Second", "@ben can you look"):
        _say(api, asked, text)
    real, counted = thread_rail._unread_groups, []

    def spy(c, v, roots):
        counted.extend(roots)
        return real(c, v, roots)

    monkeypatch.setattr(thread_rail, "_unread_groups", spy)
    alone = get(api, "threads/catch-up/count", "ben-test")
    assert alone["ids"] == [asked, news] and [m["id"] for m in alone["mentions"]] == [asked], alone
    assert asked not in counted and news in counted, counted
    rail = get(api, "threads/rail", "ben-test")
    assert (rail["catch_up"], rail["catch_up_ids"]) == (alone["count"], alone["ids"])
    [card, _] = get(api, "threads/catch-up", "ben-test")["items"]
    assert card["thread"]["id"] == asked and card["mention"]
    assert (card["new_count"], card["new_count_partial"]) == (3, False), card


OLD_LEGACY_HOMES = (
    "SELECT x.id, r.id, r.owner_id FROM conversations r JOIN conversations x ON x.root_id=r.id "
    "WHERE r.audience='home' AND EXISTS (SELECT 1 FROM messages lm WHERE lm.conversation_id=r.id "
    "AND lm.legacy_audience IS NOT NULL)"
)


def test_the_legacy_homes_are_the_homes_whose_own_messages_hold_shared_room_history(api):
    """Cara's Home holds shared-room history and has a sub-thread; Ben's Home holds none; a members thread and a
    sub-thread of Ben's Home hold some but are no Home of their own. The index walk finds Cara's Home and its
    sub-thread, the rows the full scan finds, and nothing else."""
    with api.app.state.store.transaction() as c:
        cara, ben = (threads.home(c, a)["id"] for a in ("human:cara", "human:ben"))
        old = threads.post(c, "human:cara", cara, "From the shared room")
        side = threads.sub_thread(c, "human:cara", old["id"])["id"]
        elsewhere = threads.post(
            c,
            "human:ben",
            threads.sub_thread(c, "human:ben", threads.post(c, "human:ben", ben, "Mine")["id"])["id"],
            "Reply",
        )
        legacy = [old["id"], elsewhere["id"]]
    members = _members_thread(api, "Shared")
    _say(api, members, "Old")
    with api.app.state.store.transaction() as c:
        legacy.append(c.execute("SELECT id FROM messages WHERE conversation_id=?", (members,)).fetchone()[0])
        c.execute(
            f"UPDATE messages SET legacy_audience='shared:ops' WHERE id IN ({','.join('?' * len(legacy))})", legacy
        )
        found = sorted(tuple(r) for r in c.execute(threads.LEGACY_HOMES_SQL))
        assert found == sorted(tuple(r) for r in c.execute(OLD_LEGACY_HOMES))
        assert {r[0] for r in found} == {cara, side} and {r[1:] for r in found} == {(cara, "human:cara")}, found
