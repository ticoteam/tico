"""Catch up shows every thread with a new message the reader may read, however many unread they have (spec P530).

Every new message that can hide (restricted, as every production message is now) takes the per-message check. The walk
behind the badge only asks whether a root has one: it checks each root's oldest first, every root getting its turn,
within CATCH_UP_HIDDEN for the whole walk. The cards a page shows and the rail's Unread rows then get their whole count
within CATCH_UP_COUNTED, marked `new_count_partial` when it stops there.

The count route (GET /api/v2/threads/catch-up/count) is the badge the rail and Catch up give, with the same roots in the
same order as tasks finish, are posted in again and reopen; it names the mention roots and the DMs from a person the
menu dots, by id only (spec #628). A finished task's thread is brought back by its first post the reader may read, read
oldest first in rounds, and a slow read names where its time went in the flight recorder's sample. Fictional people
only: ana writes, ben reads, cara."""

import dataclasses
import json
import sqlite3
import time
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from backend import flight, thread_rail, threads
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import as_member, get, headers  # noqa: F401  (the fixture and its helpers)
from backend.tests.helpers.task_privacy_reads import traced, traced_get
from backend.tests.helpers.thread_rail_batches import EARLIER
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)

BEN = Identity("human:ben", "human", "ben@acme.example")
HIDE = "UPDATE messages SET restricted=1, legacy_audience='shared:nobody' WHERE id IN ({})"


def seed(api, sizes, *, title="T", audience="members", hidden=0):
    """One root per size, each with that many new messages for ben from ana, every one restricted (it takes the
    per-message check and passes it); the first `hidden` of each are made unreadable to ben. Returns the root ids. Ben
    is made a plain member first: the fixture makes him an admin, and the per-message check is about membership."""
    as_member(api, "ben@acme.example")
    roots = []
    with api.app.state.store.transaction() as c:
        for i, size in enumerate(sizes):
            root = threads.create(c, "human:ana", title=f"{title}{i}", audience=audience, members=["human:ben"])
            ids = add(c, root["id"], size)
            if hidden:
                c.execute(HIDE.format(",".join("?" * hidden)), ids[:hidden])
            roots.append(root["id"])
    return roots


def add(c, root_id, size, actor="human:ana"):
    """`size` new restricted messages from `actor` in this thread: their ids."""
    ids = [threads.post(c, actor, root_id, f"m{n}")["id"] for n in range(size)]
    for part in H.chunks(ids):
        c.execute(f"UPDATE messages SET restricted=1 WHERE id IN ({','.join('?' * len(part))})", part)
    return ids


def catch_up_all(api, limit=50):
    """Every Catch up item over all its pages, and each page's `count`."""
    items, counts, cursor = [], [], None
    while True:
        path = f"threads/catch-up?limit={limit}" + (f"&cursor={cursor}" if cursor else "")
        page = get(api, path, "ben-test")
        items += page["items"]
        counts.append(page["count"])
        cursor = page["next_cursor"]
        if not cursor:
            return items, counts


def by_root(items):
    return {it["thread"]["id"]: it for it in items}


def test_every_thread_shows_with_its_exact_count_past_200_unread(api):
    """AC-1, AC-2: the reviewer's probe, 530 unread over 4 threads. Before, the last two in thread order showed 0."""
    roots = seed(api, [200, 20, 60, 250])
    items, counts = catch_up_all(api)
    assert {r: it["new_count"] for r, it in by_root(items).items()} == dict(zip(roots, [200, 20, 60, 250]))
    assert not any(it["new_count_partial"] for it in items)
    assert counts == [4]
    assert get(api, "threads/rail", "ben-test")["catch_up"] == 4


def test_the_rails_unread_rows_hold_the_same_threads_and_counts(api):
    """AC-3: two 1:1 DMs (the rail does not hold them, so they are Unread rows) beside two threads Ben is in."""
    seed(api, [200, 20])
    dms = []
    with api.app.state.store.transaction() as c:
        for actor, size in (("human:ana", 250), ("human:cara", 60)):
            dm = threads.dm(c, actor, ["human:ben"])
            dms.append(dm["id"])
            add(c, dm["id"], size, actor)
    items, _ = catch_up_all(api)
    rail = get(api, "threads/rail", "ben-test")
    unread = {r["id"]: r["new_count"] for r in rail["unread"]}
    assert unread == {dms[0]: 250, dms[1]: 60}
    assert unread == {r: it["new_count"] for r, it in by_root(items).items() if r in dms}
    assert rail["catch_up"] == 4 and not any(r["new_count_partial"] for r in rail["unread"])


def test_a_thread_whose_new_messages_are_all_hidden_does_not_show(api):
    """AC-4: the per-message check still decides; a root with nothing Ben may read is neither shown nor counted."""
    [hidden] = seed(api, [5], title="Hidden", hidden=5)
    [shown] = seed(api, [3], title="Shown")
    items, counts = catch_up_all(api)
    assert list(by_root(items)) == [shown] and counts == [1]
    assert hidden not in get(api, "threads/rail", "ben-test")["catch_up_ids"]


def test_a_count_leaves_out_the_messages_the_reader_may_not_read(api):
    """AC-5: 30 new, the oldest 10 hidden from Ben (so the walk's first checks fail before one passes): 20 new."""
    [root] = seed(api, [30], hidden=10)
    [item] = catch_up_all(api)[0]
    assert item["thread"]["id"] == root and item["new_count"] == 20 and not item["new_count_partial"]


def test_a_hundred_threads_past_the_budget_all_show(api, monkeypatch):
    """AC-6: 100 threads of 25 (2,500 that can hide) with the walk's budget at 150: every root still has a turn and
    shows, none with 0. The budget is lowered so the test stays small; the shape is the same at 2,000."""
    monkeypatch.setattr(thread_rail, "CATCH_UP_HIDDEN", 150)
    roots = seed(api, [25] * 100)
    items, counts = catch_up_all(api, limit=50)
    assert set(by_root(items)) == set(roots) and set(counts) == {99}
    assert all(it["new_count"] > 0 for it in items)


def test_a_count_past_the_page_budget_is_marked_partial_never_zero(api, monkeypatch):
    """AC-7: with CATCH_UP_COUNTED at 40 over 4 threads of 30, each card is marked partial and shows at least the
    messages it lists (20), never 0 and never the whole 30."""
    monkeypatch.setattr(thread_rail, "CATCH_UP_COUNTED", 40)
    roots = seed(api, [30, 30, 30, 30])
    items, _ = catch_up_all(api)
    assert set(by_root(items)) == set(roots)
    assert all(it["new_count_partial"] and len(it["messages"]) <= it["new_count"] < 30 for it in items), items


def test_a_count_that_ends_exactly_at_the_page_budget_is_whole(api, monkeypatch):
    """Review 1: two threads of 5 with CATCH_UP_COUNTED at 10 are counted whole, not "5+"."""
    monkeypatch.setattr(thread_rail, "CATCH_UP_COUNTED", 10)
    seed(api, [5, 5])
    items, _ = catch_up_all(api)
    assert [(it["new_count"], it["new_count_partial"]) for it in items] == [(5, False), (5, False)]


def test_a_thread_whose_oldest_25_of_30_are_hidden_still_shows(api):
    """Review 1: the walk keeps widening its rounds (1, 4, 16, 64 ...) while budget is left, so a long run of hidden
    messages before the first readable one does not drop the thread: 30 new, 25 hidden, "5 new"."""
    [root] = seed(api, [30], hidden=25)
    [item] = catch_up_all(api)[0]
    assert item["thread"]["id"] == root and (item["new_count"], item["new_count_partial"]) == (5, False)
    assert get(api, "threads/rail", "ben-test")["catch_up"] == 1


def test_a_readable_thread_behind_a_full_batch_of_hidden_ones_still_shows(api):
    """Review 1: 100 newer threads of 21 messages all hidden from Ben fill the first batch; their later rounds keep a
    check for every root a later batch could bring, so the older readable thread in batch 2 still gets its turn."""
    [readable] = seed(api, [1], title="Readable")
    seed(api, [21] * 100, title="H", hidden=21)
    items, counts = catch_up_all(api)
    assert list(by_root(items)) == [readable] and counts == [1]


def test_the_walks_budget_is_one_for_all_its_batches_and_a_cut_is_recorded(api, monkeypatch):
    """Spec step 2: CATCH_UP_HIDDEN is spent once over the whole walk, not again each batch. With 2 roots a batch and 3
    checks in all, 4 readable roots get 3 checks: 3 show, and the fourth is recorded as `catch_up_unchecked` in the
    flight recorder's events."""
    monkeypatch.setattr(thread_rail, "CATCH_UP_BATCH", 2)
    monkeypatch.setattr(thread_rail, "CATCH_UP_HIDDEN", 3)
    rec = flight.Recorder()
    monkeypatch.setattr(flight, "ACTIVE", rec)
    seed(api, [1, 1, 1, 1])
    with api.app.state.store.read_transaction() as c:
        count, _, _ = thread_rail.catch_up_count(c, threads.viewer(api.app.state.auth, BEN))
    assert count == 3
    taken = rec.take(int(time.time()) // 60 * 60)
    with flight.tables(api.app.state.store, write=True) as c:
        flight.write(c, taken)
        rows = c.execute("SELECT detail FROM flight_events WHERE kind='catch_up_unchecked'").fetchall()
    assert [json.loads(r[0]) for r in rows] == [{"reader": "human:ben", "roots": 1}]


def test_pages_show_each_thread_once_and_agree_on_the_count(api):
    """AC-8: the probe's 4 threads, 2 a page."""
    roots = seed(api, [200, 20, 60, 250])
    items, counts = catch_up_all(api, limit=2)
    assert sorted(it["thread"]["id"] for it in items) == sorted(roots) and counts == [4, 4]


def _statements(api, path):
    if path == "badge":  # the walk alone, as the sidebar's badge runs it
        seen = []
        with api.app.state.store.read_transaction() as c:
            v = threads.viewer(api.app.state.auth, BEN)
            c.set_trace_callback(seen.append)
            try:
                thread_rail.catch_up_count(c, v)
            finally:
                c.set_trace_callback(None)
        return len(seen)
    return traced_get(api, path, "ben-test")[1]


@pytest.mark.parametrize("path", ["threads/catch-up", "threads/rail", "badge"])
def test_statements_stay_flat_as_a_threads_messages_grow(api, path):
    """AC-9 (the P09 rule), messages: one thread of 50 restricted messages then 500 adds at most 15 statements."""
    [root] = seed(api, [50])
    small = _statements(api, path)
    with api.app.state.store.transaction() as c:
        add(c, root, 450)
    assert _statements(api, path) - small <= 15


@pytest.mark.parametrize("path", ["threads/catch-up?limit=1", "badge"])
def test_statements_stay_flat_as_threads_grow(api, path):
    """AC-9, threads: 10 then 100 threads holding restricted messages add at most 15 statements to the walk and to a
    page of one card. (The rail's own page reads each thread it lists as a row; that is its listing, not Catch up.)"""
    seed(api, [2] * 10, title="Ten")
    ten = _statements(api, path)
    seed(api, [2] * 90, title="Hundred")
    assert _statements(api, path) - ten <= 15


def test_each_batch_of_roots_costs_a_fixed_number_of_statements(api):
    """AC-9, batches (as amended 2026-11-17): roots whose new messages are all hidden make the walk read on, 100 roots
    a batch. Each extra batch adds at most 10 statements, however many of its roots hold messages to check."""
    seed(api, [1], title="Shown")
    seed(api, [1] * 99, title="H", hidden=1)  # 100 roots: one batch
    one = _statements(api, "badge")
    seed(api, [1] * 200, title="M", hidden=1)  # 300 roots: three batches
    three = _statements(api, "badge")
    print(f"walk: 1 batch {one}, 3 batches {three} statements")
    assert (three - one) / 2 <= 10, (one, three)


@pytest.mark.slow
def test_bench_a_thousand_roots_and_2500_hidden_unread(api):
    """AC-10 (bench): one reader, 1,000 roots, 2,500 new messages that can hide, walked to the end (the walk behind
    the badge stops at 99 items; a later page walks on). Prints its time against the spec's 150 ms for the PR: 121 to
    156 ms on a quiet two-CPU machine, most of it the per-message check itself, one a root, and 442 ms once on a busy
    one. So it asserts the statements, which do not depend on the machine: at most 150 for the whole walk."""
    seed(api, [3] * 500 + [2] * 500, title="B")
    with api.app.state.store.read_transaction() as c:
        v = threads.viewer(api.app.state.auth, BEN)
        seen = []
        c.set_trace_callback(seen.append)
        started = time.perf_counter()
        items = list(thread_rail._walk(c, v, thread_rail._flags(c, v)))
        ms = (time.perf_counter() - started) * 1000
        c.set_trace_callback(None)
    print(f"walk: {ms:.0f} ms (spec: at most 150), {len(seen)} statements, {len(items)} items")
    assert len(items) == 1000 and len(seen) <= 150


def say(api, thread_id, text, token="ana-test"):
    response = api.post(f"/api/v2/threads/{thread_id}/messages", json={"text": text}, headers=headers(token))
    assert response.status_code == 200, response.text
    return response.json()


def members_thread(api, title, members=("human:ben", "human:cara"), task=None, token="ana-test"):
    """A members thread Ana starts (tied to `task` when given)."""
    payload = {"title": title, "audience": "members", "members": list(members)}
    if task:
        payload["task_id"] = task["id"]
    response = api.post("/api/v2/threads", json=payload, headers=headers(token))
    assert response.status_code == 200, response.text
    return response.json()


def group_dm(api, members, title, token="ana-test"):
    response = api.post("/api/v2/threads/dm", json={"members": list(members), "title": title}, headers=headers(token))
    assert response.status_code == 200, response.text
    return response.json()


def make_task(api, title):
    response = api.post(
        "/api/v2/tasks", json={"owner": "human:ben", "title": title, "body": "Details."}, headers=headers("ana-test")
    )
    assert response.status_code == 200, response.text
    return response.json().get("task", response.json())


def change_task(api, task, status):
    """A finish (done, closed) or a reopen (open) of the task at the version it was last read at."""
    if status == "done":
        path, body = f"/api/v2/tasks/{task['id']}/done", {"version": task["version"]}
    else:
        to = "closed" if status == "closed" else "reopen"
        path, body = f"/api/v2/tasks/{task['id']}/move", {"to": to, "why": "Plans changed.", "version": task["version"]}
    response = api.post(path, json=body, headers=headers("ana-test"))
    assert response.status_code == 200, response.text
    return response.json().get("task", response.json())


def task_thread(api, task, title):
    """A members thread on the task (ben and cara in it) with one message from Ana that Ben has not read."""
    thread = members_thread(api, title, task=task)
    say(api, thread["id"], "Numbers are in the sheet")
    return thread


def _badges(api, token="ben-test"):
    """(the count route's answer, the rail's count and ids, Catch up's count and its first page's roots)."""
    alone = get(api, "threads/catch-up/count", token)
    rail = get(api, "threads/rail", token)
    page = get(api, f"threads/catch-up?limit={thread_rail.CATCH_UP_MAX_LIMIT}", token)
    return alone, (rail["catch_up"], rail["catch_up_ids"]), (page["count"], [i["thread"]["id"] for i in page["items"]])


def _agree(api, token="ben-test"):
    alone, rail, page = _badges(api, token)
    assert (alone["count"], alone["ids"]) == rail, (alone, rail)
    assert alone["count"] == page[0] and alone["ids"][: len(page[1])] == page[1], (alone, page)
    return alone["ids"]


def test_the_count_is_the_rails_and_catch_ups_as_tasks_finish_revive_and_reopen(api):
    plain = make_task(api, title="Still open")
    open_room = task_thread(api, plain, title="Open")
    finished = make_task(api, title="Finished")
    room = task_thread(api, finished, title="Finished room")
    assert {open_room["id"], room["id"]} <= set(_agree(api))
    # Done: its unread message came before the finish, so the room leaves the count for everyone.
    finished = change_task(api, finished, "done")
    assert room["id"] not in _agree(api) and open_room["id"] in _agree(api)
    assert room["id"] not in _agree(api, "cara-test")
    # A person's post after the finish brings it back.
    say(api, room["id"], "One more number", token="cara-test")
    assert room["id"] in _agree(api)
    # Reopened, a finished task's room with only old unread messages is back too.
    other = make_task(api, title="Reopened")
    other_room = task_thread(api, other, title="Reopened room")
    other = change_task(api, other, "closed")
    assert other_room["id"] not in _agree(api)
    change_task(api, other, "open")
    assert other_room["id"] in _agree(api)


ORDER = "SELECT id, activity FROM (SELECT r.id"  # the walk's ordering of a phase's roots
BATCH = "SELECT * FROM conversations WHERE id IN"  # a batch's rows, read whole


def test_catch_up_orders_each_phases_roots_once_however_many_batches_it_reads(api, monkeypatch):
    """120 threads with something new for Ben, a few mentioning him, read 20 roots a batch: the badge's walk reads the
    rest's phase in several batches and orders it, and the mentions' phase, once each. Catch up's pages go on from
    their cursor and list every thread once, the badge's first, in its order."""
    made = []
    for n in range(120):
        thread = members_thread(api, f"Topic {n}")
        say(api, thread["id"], "@ben look" if n % 40 == 0 else "Numbers are in")
        made.append(thread["id"])
    monkeypatch.setattr(thread_rail, "CATCH_UP_BATCH", 20)
    alone, statements = traced(api, lambda: get(api, "threads/catch-up/count", "ben-test"))
    assert alone["count"] == thread_rail.CATCH_UP_SHOWN and set(alone["ids"]) <= set(made)
    assert len([s for s in statements if ORDER in s]) == 2  # one a phase: mentions, then the rest
    assert len([s for s in statements if BATCH in s]) >= 5  # 99 roots, 20 a batch
    shown, cursor = [], None
    while True:
        query = "threads/catch-up?limit=30" + (f"&cursor={cursor}" if cursor else "")
        page, statements = traced(api, lambda q=query: get(api, q, "ben-test"))
        # The page's walk orders each phase it has left once; one from a cursor walks again from the start for the count.
        assert len([s for s in statements if ORDER in s]) <= (2 if cursor is None else 4)
        shown += [i["thread"]["id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    # Pages go past the badge's 99, each thread once; the badge's are their first.
    assert sorted(shown) == sorted(made) and shown[: len(alone["ids"])] == alone["ids"]


def test_the_badge_is_a_304_while_it_is_unchanged_and_a_new_answer_after_a_post(api):
    """The badge every open page polls answers 304 with no body while Catch up is unchanged for the reader, and its
    new count once someone posts (backend/json_response.py TAGGED)."""
    thread = members_thread(api, "Quarterly numbers")
    say(api, thread["id"], "Numbers are in the sheet")
    path = "/api/v2/threads/catch-up/count"
    first = api.get(path, headers=headers("ben-test"))
    tag = first.headers.get("etag")
    assert first.status_code == 200 and tag and first.json()["count"] == 1
    again = api.get(path, headers={**headers("ben-test"), "If-None-Match": tag})
    assert again.status_code == 304 and again.content == b"" and again.headers["etag"] == tag
    other = members_thread(api, "Office move")
    say(api, other["id"], "Boxes arrive Monday")
    moved = api.get(path, headers={**headers("ben-test"), "If-None-Match": tag})
    assert moved.status_code == 200 and moved.json()["count"] == 2 and moved.headers["etag"] != tag


def _old_maybe_unread_roots(c, v):
    """threads.maybe_unread_roots as it was: the open-thread index read from 0, the migration's floor tested per row."""
    unread = c.execute(
        "SELECT s.root_id FROM conversations s INDEXED BY conversations_unread_threads LEFT JOIN thread_followers f "
        f"ON f.thread_id=s.id AND f.actor=:me WHERE {threads._SUBTREE_OPEN} AND s.last_unread_seq>0 "
        f"AND s.last_unread_seq>{threads._subtree_mark(c, v)} AND s.root_id IS NOT NULL",
        {"me": v.actor},
    )
    roots = {row[0] for row in unread}
    roots.update(row[0] for row in c.execute(threads._to_viewer_roots(c, v), {"me": v.actor}) if row[0] is not None)
    return sorted(roots)


def _steps(c, read):
    steps = [0]
    c.set_progress_handler(lambda: steps.__setitem__(0, steps[0] + 1), 1)
    try:
        return read(), steps[0]
    finally:
        c.set_progress_handler(None, 1)


def test_the_candidate_roots_skip_threads_the_migration_carried_and_lose_none(api):
    """Catch up's candidate roots are read from the threads migration's floor on: a thread whose last unread message
    the migration carried is passed over without a test of its own, and every root the old read found is still found
    (threads Ben follows and never read, ones he read part way, sub-threads, one he does not follow)."""
    old = 40
    with api.app.state.store.transaction() as c:
        for k in range(old):
            tid = threads.create(c, "human:ana", title=f"Carried {k}", audience="members", members=["human:ben"])["id"]
            threads.post(c, "human:ana", tid, f"Carried note {k}")
        carried = c.execute("SELECT value FROM sequences WHERE name='messages'").fetchone()[0]
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key,value) VALUES(?,?)",
            (threads.MIGRATION_KEY, json.dumps({"at": "2026-10-01T00:00:00Z", "seq": carried})),
        )
    fresh = members_thread(api, "Budget review")
    say(api, fresh["id"], "First draft is up")
    read_part = members_thread(api, "Hiring plan")
    say(api, read_part["id"], "Two roles open")
    with api.app.state.store.transaction() as c:
        threads.mark_all_read(c, threads.actor_viewer(c, "human:ben"), read_part["id"])
        branch = threads.post(c, "human:ana", read_part["id"], "Interview loop")
        threads.post(c, "human:cara", read_part["id"], "In a branch", parent_message_id=branch["id"])
    with api.app.state.store.transaction() as c:
        company = threads.create(c, "human:cara", title="All hands", audience="company")["id"]
        threads.post(c, "human:cara", company, "Agenda is posted")
    with api.app.state.store.read_transaction() as c:
        for actor in ("human:ben", "human:cara", "human:ana"):
            v = threads.actor_viewer(c, actor)
            threads.maybe_unread_roots(c, v)  # the viewer's own reads (its marks, the floor) done before counting
            was, before = _steps(c, lambda: _old_maybe_unread_roots(c, v))
            now, after = _steps(c, lambda: threads.maybe_unread_roots(c, v))
            assert now == was, actor
            # Each carried thread was a row the old read tested; now none is read.
            assert after + 10 * old <= before, (actor, before, after)
        ben_roots = set(threads.maybe_unread_roots(c, threads.actor_viewer(c, "human:ben")))
    assert {fresh["id"], read_part["id"], company} <= ben_roots


def catch_up_mentions(api, token="ben-test"):
    """The roots among Catch up's first CATCH_UP_SHOWN items, over its pages, that mention the reader, in order."""
    items, cursor = [], None
    while len(items) < thread_rail.CATCH_UP_SHOWN:
        path = f"threads/catch-up?limit={thread_rail.CATCH_UP_MAX_LIMIT}" + (f"&cursor={cursor}" if cursor else "")
        page = get(api, path, token)
        items += page["items"]
        cursor = page["next_cursor"]
        if not cursor:
            break
    return [it["thread"]["id"] for it in items[: thread_rail.CATCH_UP_SHOWN] if it["mention"]]


def test_the_count_names_the_mention_roots_catch_up_lists_in_its_order(api):
    """Ben, a plain member: threads that mention him among threads that only have news, a 1:1 DM from Cara that
    mentions him, a thread whose mention he may not read, a group DM he was mentioned in and then removed from, and a
    thread with over 200 unread for him that mentions him. The count route's `mentions` are Catch up's mention items,
    in order; the DM names Cara, by id only; the hidden mention and the DM he lost are in neither, and no name is."""
    as_member(api, "ben@acme.example")
    plain = [members_thread(api, f"News {n}") for n in range(4)]
    for t in plain:
        say(api, t["id"], "Numbers are in")
    mentioned = [members_thread(api, f"Ask {n}") for n in range(3)]
    for t in mentioned:
        say(api, t["id"], "@ben can you look")
    dm = api.get("/api/v2/threads/dm", params={"with": "human:ben"}, headers=headers("cara-test")).json()
    say(api, dm["id"], "@ben quick one", token="cara-test")
    hidden = members_thread(api, "Hidden ask")
    hidden_msg = say(api, hidden["id"], "@ben not for you")
    lost = group_dm(api, ["human:ben", "human:cara"], "Lost")
    say(api, lost["id"], "@ben before you go")
    gone = api.delete(f"/api/v2/threads/{lost['id']}/members/human:ben", headers=headers("ana-test"))
    assert gone.status_code == 200, gone.text
    busy = members_thread(api, "Busy")
    with api.app.state.store.transaction() as c:
        ids = [threads.post(c, "human:ana", busy["id"], f"m{n}")["id"] for n in range(210)]
        for part in H.chunks(ids):
            c.execute(f"UPDATE messages SET restricted=1 WHERE id IN ({','.join('?' * len(part))})", part)
        c.execute(HIDE.format("?"), (hidden_msg["id"],))
    say(api, busy["id"], "@ben the last one")

    raw = api.get("/api/v2/threads/catch-up/count", headers=headers("ben-test"))
    assert raw.status_code == 200, raw.text
    answer = raw.json()
    expected = catch_up_mentions(api)
    assert [m["id"] for m in answer["mentions"]] == expected
    assert {t["id"] for t in mentioned} | {dm["id"], busy["id"]} == set(expected)
    assert hidden["id"] not in expected and lost["id"] not in json.dumps(answer)
    # The count and its roots are the count route's as before.
    assert answer["count"] == len(answer["ids"]) and set(expected) <= set(answer["ids"])
    by_id = {m["id"]: m for m in answer["mentions"]}
    assert by_id[dm["id"]]["audience"] == "personal" and by_id[dm["id"]]["with"] == "human:cara"
    assert by_id[busy["id"]]["audience"] == "members" and "with" not in by_id[busy["id"]]
    assert '"name"' not in raw.text and "Cara" not in raw.text


def test_every_mentioned_thread_is_named_not_only_the_first_page(api):
    """25 threads mention Ben: the count route names all 25, where the first page of 20 cards held only 20."""
    made = [members_thread(api, f"Ask {n}") for n in range(25)]
    for t in made:
        say(api, t["id"], "@ben please")
    answer = get(api, "threads/catch-up/count", "ben-test")
    assert {m["id"] for m in answer["mentions"]} == {t["id"] for t in made}


@pytest.fixture
def recorded(tmp_path, api_database):
    """The api fixture's company on an app with the flight recorder on, and every request the recorder is handed."""
    from backend.app import create_app
    from backend.tests.helpers.api import api_settings
    from backend.tests.helpers.api_app import seed

    settings = dataclasses.replace(api_settings(tmp_path), flight_recorder=True)
    if api_database is not None:
        with closing(sqlite3.connect(api_database.as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(settings.db_path)) as target:
                source.backup(target)
    app = create_app(settings)
    seen = []
    with TestClient(app) as client:
        with app.state.store.transaction() as c:
            seed(c)
        rec = app.state.flight
        handed = rec.request

        def request(route, caller, status, ms, nbytes=0, actor="", cost=None, client=""):
            seen.append((route, ms, cost))
            return handed(route, caller, status, ms, nbytes, actor, cost, client)

        rec.request = request
        yield client, seen


@pytest.mark.parametrize(
    ("path", "route", "names"),
    [
        ("threads/catch-up?limit=20", "GET /api/v2/threads/catch-up", {"flags", "walk", "cards", "encode"}),
        ("threads/catch-up/count", "GET /api/v2/threads/catch-up/count", {"flags", "walk", "mentions", "encode"}),
    ],
)
def test_a_catch_up_read_names_where_its_time_went(recorded, path, route, names):
    """A catch-up read names its own parts in its slow sample, and the sign-in is a part too."""
    api, seen = recorded
    with api.app.state.store.transaction() as c:
        for n in range(40):
            root = threads.create(c, "human:ana", title=f"T{n}", audience="members", members=["human:ben"])
            for m in range(8):
                threads.post(c, "human:ana", root["id"], ("@ben " if n % 5 == 0 and not m else "") + f"m{m}")
    seen.clear()
    get(api, path, "ben-test")
    ((_, _, cost),) = [s for s in seen if s[0] == route]
    parts = cost[4]
    assert names | {"auth"} <= set(parts), parts


def test_a_slow_samples_parts_reach_the_database_the_view_and_the_file(recorded, monkeypatch):
    api, _ = recorded
    rec = api.app.state.flight
    rec.request(
        "GET /api/v2/threads/catch-up", "human", 200, 1500, 10, "human:ben", [9.0, 0.0, 3, {}, {"walk": 1200.4}]
    )
    rec.request("GET /api/v2/tasks", "human", 200, 1600, 10, "human:ben", [9.0, 0.0, 3, {}])  # no parts named
    minute = int(time.time()) // 60 * 60
    rec.drain(minute)
    taken = rec.take(minute)
    store = api.app.state.store
    with flight.tables(store, write=True) as c:
        flight.write(c, taken)
    with store.read() as c:
        slow = flight.view(c, minutes=10, sections={"slow"}, now=int(time.time()) + 60)["slow"]
    named = [r for r in slow if r["route"] == "GET /api/v2/threads/catch-up"]
    assert named and named[0]["parts"] == {"walk": 1200.4}
    assert all("parts" not in r for r in slow if r["route"] == "GET /api/v2/tasks")
    filed = [r for r in rec.pop_slow() if r["route"] == "GET /api/v2/threads/catch-up"]
    assert filed and filed[0]["parts"] == {"walk": 1200.4}


def test_catch_up_checks_each_flagged_message_once_and_keeps_each_answer(api, monkeypatch):
    """A mention is found by the open-attention read and again by the mentions past the reader's mark: its thread and
    per-message check run once for both, and each read keeps that answer. A mention Ben may read stays a mention item
    with its message, and one he may not stays out of both, as do its thread's ids."""
    shown = members_thread(api, "Vendor pick")
    shown_msg = say(api, shown["id"], "@ben can you look")
    hidden = members_thread(api, "Hidden pick")
    hidden_msg = say(api, hidden["id"], "@ben not for you")
    with api.app.state.store.transaction() as c:
        c.execute(HIDE.format("?"), (hidden_msg["id"],))
    checked = []
    real = thread_rail._readable_ids

    def counted(c, v, light):
        checked.extend(m["id"] for m in light)
        return real(c, v, light)

    monkeypatch.setattr(thread_rail, "_readable_ids", counted)
    with api.app.state.store.read_transaction() as c:
        mentions, _, _ = thread_rail._flags(c, threads.actor_viewer(c, "human:ben"))
    assert mentions == {shown["id"]: [shown_msg["id"]]}
    assert checked.count(shown_msg["id"]) == 1 and checked.count(hidden_msg["id"]) == 1
    assert [m["id"] for m in get(api, "threads/catch-up/count", "ben-test")["mentions"]] == [shown["id"]]


def list_dm_asks(api, token, me):
    """The DMs the menu dotted from the ranked thread list (web asksOf before `dms`): a root of audience personal with
    unread for the reader whose first other member is a person, as (id, that member)."""
    body = get(api, "threads?sort=recent&limit=50", token)
    out = set()
    for t in [*(body.get("threads") or []), *(body.get("dms") or [])]:
        if t.get("parent_id") or t.get("archived_at") or t.get("audience") != "personal":
            continue
        if not (t.get("me") or {}).get("unread"):
            continue
        listed = t.get("dm_with") or (t.get("members") or {}).get("members") or []
        others = [m["actor"] for m in listed if m.get("actor") and m["actor"] != me]
        if others and others[0].startswith("human:"):
            out.add((t["id"], others[0]))
    return out


def test_the_count_names_each_dm_from_a_person_the_thread_list_dots(api):
    """Ben has a 1:1 DM from Cara with news, a 1:1 DM from Ana with news that he muted, and a group DM with news. The
    count's `dms` are the ones the thread list would dot (muted too), each with its first other member by id only;
    once he reads Cara's, it leaves, and one where only he wrote is never named."""
    as_member(api, "ben@acme.example")
    cara = api.get("/api/v2/threads/dm", params={"with": "human:ben"}, headers=headers("cara-test")).json()
    say(api, cara["id"], "Lunch?", token="cara-test")
    ana = api.get("/api/v2/threads/dm", params={"with": "human:ben"}, headers=headers("ana-test")).json()
    say(api, ana["id"], "Numbers are in")
    muted = api.put(f"/api/v2/threads/{ana['id']}/follow", json={"notify": "muted"}, headers=headers("ben-test"))
    assert muted.status_code == 200, muted.text
    pair = group_dm(api, ["human:ben", "human:cara"], "Pair")
    say(api, pair["id"], "Both of you")

    raw = api.get("/api/v2/threads/catch-up/count", headers=headers("ben-test"))
    assert raw.status_code == 200, raw.text
    dms = {(d["id"], d["with"]) for d in raw.json()["dms"]}
    assert dms == list_dm_asks(api, "ben-test", "human:ben")
    assert {(cara["id"], "human:cara"), (ana["id"], "human:ana")} <= dms
    assert pair["id"] in {d for d, _ in dms}
    assert "Cara" not in raw.text and '"name"' not in raw.text
    # A bot reads no DM asks: it has no menu.
    with api.app.state.store.read_transaction() as c:
        assert thread_rail.human_dm_asks(c, threads.viewer(api.app.state.auth, "bot:ops")) == []

    read = api.post(f"/api/v2/threads/{cara['id']}/read-all", headers=headers("ben-test"))
    assert read.status_code == 200, read.text
    say(api, cara["id"], "Yes, noon", token="ben-test")
    after = {d["id"] for d in get(api, "threads/catch-up/count", "ben-test")["dms"]}
    assert cara["id"] not in after and ana["id"] in after
    assert {(d, w) for d, w in dms if d != cara["id"]} == list_dm_asks(api, "ben-test", "human:ben")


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


def test_the_badge_never_counts_a_root_that_mentions_the_reader_and_its_card_still_does(api, monkeypatch):
    """A thread that mentions Ben, with three new messages, and one with news alone: the badge lists both, mention first,
    and counts only the second's new messages; Catch up's card for the first still says three, exactly, and the rail
    and the count route agree."""
    asked, news = members_thread(api, "Ask")["id"], members_thread(api, "News")["id"]
    say(api, news, "Numbers are in")
    for text in ("First", "Second", "@ben can you look"):
        say(api, asked, text)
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
    members = members_thread(api, "Shared")["id"]
    say(api, members, "Old")
    with api.app.state.store.transaction() as c:
        legacy.append(c.execute("SELECT id FROM messages WHERE conversation_id=?", (members,)).fetchone()[0])
        c.execute(
            f"UPDATE messages SET legacy_audience='shared:ops' WHERE id IN ({','.join('?' * len(legacy))})", legacy
        )
        found = sorted(tuple(r) for r in c.execute(threads.LEGACY_HOMES_SQL))
        assert found == sorted(tuple(r) for r in c.execute(OLD_LEGACY_HOMES))
        assert {r[0] for r in found} == {cara, side} and {r[1:] for r in found} == {(cara, "human:cara")}, found
