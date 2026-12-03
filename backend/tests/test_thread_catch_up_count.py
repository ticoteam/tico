"""Catch up's count alone (GET /api/v2/threads/catch-up/count) is the badge the rail and Catch up give, with the same
roots in the same order, as tasks finish, are posted in again and reopen; and one Catch up orders each phase's roots
once, however many batches it reads. Fictional people only: ana (owner), ben and cara (humans)."""

import json

from backend import thread_rail, threads
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend.tests.helpers.api import get, headers  # noqa: F401  (the fixture)
from backend.tests.helpers.task_privacy_reads import traced


def say(api, thread_id, text, token="ana-test"):
    response = api.post(f"/api/v2/threads/{thread_id}/messages", json={"text": text}, headers=headers(token))
    assert response.status_code == 200, response.text


def new_thread(api, title, members=("human:ben", "human:cara"), task=None):
    """A members thread Ana starts (tied to `task` when given)."""
    payload = {"title": title, "audience": "members", "members": list(members)}
    if task:
        payload["task_id"] = task["id"]
    response = api.post("/api/v2/threads", json=payload, headers=headers("ana-test"))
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
    thread = new_thread(api, title, task=task)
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
        thread = new_thread(api, f"Topic {n}")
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
    thread = new_thread(api, "Quarterly numbers")
    say(api, thread["id"], "Numbers are in the sheet")
    path = "/api/v2/threads/catch-up/count"
    first = api.get(path, headers=headers("ben-test"))
    tag = first.headers.get("etag")
    assert first.status_code == 200 and tag and first.json()["count"] == 1
    again = api.get(path, headers={**headers("ben-test"), "If-None-Match": tag})
    assert again.status_code == 304 and again.content == b"" and again.headers["etag"] == tag
    other = new_thread(api, "Office move")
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
    fresh = new_thread(api, "Budget review")
    say(api, fresh["id"], "First draft is up")
    read_part = new_thread(api, "Hiring plan")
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
