"""The Tasks page's search and filters on the server (backend/task_match.py, perf I16): a search or a filter answers
bounded keyset pages; a private task is in no page and no `next_after`; a page starts after the last row given whatever
moved meanwhile; a catch-up takes the same filters."""

import json
import re
import urllib.parse

import pytest

from backend import hubdb as H
from backend.tests.helpers.api import get, post


def product(api):
    stage = {"owner": "assignee", "requirements": [{"kind": "owner_done"}]}
    record = {
        "name": "Product",
        "goal": "Specs that ship",
        "stages": [{"id": "spec", "name": "Spec", **stage}, {"id": "build", "name": "Build", **stage}],
    }
    return post(api, "pipelines/product", record)["pipeline"]


def read(api, query, token="ana-test"):
    return get(api, "tasks?brief=1&" + query, token=token)


def every_page(api, query, limit, token="ana-test"):
    """Every row a person reaches: the first page, then More until it goes away (`next_after`). Also the pages."""
    rows, pages, after = [], [], None
    while True:
        page = read(api, f"{query}&limit={limit}" + (f"&after={after}" if after else ""), token=token)
        rows += page["tasks"]
        pages.append(len(page["tasks"]))
        after = page["next_after"]
        if not after:
            return rows, pages
        assert len(pages) < 100


def make_view(api):
    """A pipeline of varied open tasks: owners, requesters, stages, labels, numbers, dates, one past its due date, a pushed-past
    one, a snoozed one, and a private one Cara may not read."""
    product(api)
    now = H.now()
    made = []

    def task(title, owner="ben", token="ana-test", **more):
        t = post(
            api,
            "tasks",
            {"title": title, "body": "Body words never match.", "owner": owner, "pipeline": "product", **more},
            token=token,
        )
        made.append(t)
        return t

    task("Cut latency on task open", labels=["perf", "ui"])
    task("Latency budget for Home", owner="cara", labels=["perf"], due=H.shift(now, days=-2))
    task("Straße und Ümlaut CAFÉ", owner="ops", due=H.shift(now, days=3))
    task("Rename the billing page", owner="cara", token="ben-test", due=H.shift(now, days=30))
    task("ship the zzqx-free build", token="cara-test", labels=["release-1"])
    for i in range(12):
        task(f"Plain task {i}", owner=["ben", "cara", "ops"][i % 3], token=["ana-test", "ben-test"][i % 2])
    pushed = task("Guest checkout", labels=["ui"])
    post(api, f"tasks/{pushed['id']}/move", {"to": "build", "why": "The spec is in the PR"})
    task("Late one in spec", owner="cara", due=H.shift(now, days=-1))
    secret = task("Secret latency plan", private=True, labels=["perf"])
    snoozed = task("Snoozed latency idea")
    post(api, f"tasks/{snoozed['id']}/snooze", {"until": H.shift(now, days=5)[:10]})
    return made, secret


VIEW = "pipeline=product&status=open&snoozed=all&sort=queue"


def test_a_private_match_is_in_no_page_and_no_more_signal(api):
    made, secret = make_view(api)
    seen = read(api, VIEW + "&search=latency&limit=500", token="cara-test")["tasks"]
    assert secret["id"] not in {t["id"] for t in seen} and seen
    # Exactly a page of what Cara may read: no next_after because of the task she may not.
    exact = read(api, VIEW + f"&search=latency&limit={len(seen)}", token="cara-test")
    assert exact["next_after"] is None and [t["id"] for t in exact["tasks"]] == [t["id"] for t in seen]
    assert secret["id"] in {t["id"] for t in read(api, VIEW + "&search=latency&limit=500")["tasks"]}


def test_a_search_that_matches_nothing_is_one_small_answer(api):
    make_view(api)
    page = read(api, VIEW + "&search=nothing-matches-this&limit=100")
    assert page["tasks"] == [] and page["next_after"] is None and page["next_offset"] is None


def test_the_next_page_starts_after_the_last_row_whatever_moved_meanwhile(api):
    product(api)
    made = [
        post(api, "tasks", {"title": f"Report {i}", "body": "x", "owner": "ben", "pipeline": "product"})
        for i in range(6)
    ]
    first = read(api, VIEW + "&search=report&limit=3")
    assert [t["id"] for t in first["tasks"]] == [t["id"] for t in made[:3]]
    # Meanwhile a row already given is deleted, and a new matching task is added (it sorts last).
    post(api, f"tasks/{made[0]['id']}/delete", {})
    added = post(api, "tasks", {"title": "Report late", "body": "x", "owner": "ben", "pipeline": "product"})
    rest, _ = every_page(api, VIEW + "&search=report&after=" + first["next_after"], limit=3)
    assert [t["id"] for t in rest] == [t["id"] for t in made[3:]] + [added["id"]]


def test_the_archive_pages_most_recently_finished_first(api):
    product(api)
    done = []
    for i in range(5):
        t = post(api, "tasks", {"title": f"Audit {i}", "body": "x", "owner": "ben", "pipeline": "product"})
        post(api, f"tasks/{t['id']}/move", {"to": "done", "why": "Finished."})
        done.append(t["id"])
    query = "pipeline=product&status=done&snoozed=hide&sort=finished&search=audit"
    whole = read(api, query + "&limit=500")["tasks"]
    got, pages = every_page(api, query, limit=2)
    assert [t["id"] for t in got] == [t["id"] for t in whole] and set(done) == {t["id"] for t in got}
    assert pages == [2, 2, 1]


def test_a_catch_up_takes_the_same_search_and_filters(api):
    product(api)
    keep = post(api, "tasks", {"title": "Ship the latency fix", "body": "x", "owner": "ben", "pipeline": "product"})
    other = post(api, "tasks", {"title": "Write the notes", "body": "x", "owner": "ben", "pipeline": "product"})
    query = VIEW + "&search=latency&owners=human:ben"
    first = read(api, query)
    assert [t["id"] for t in first["tasks"]] == [keep["id"]]
    post(api, "tasks/" + other["id"], {"version": other["version"], "title": "Write the latency notes"})
    post(api, "tasks/" + keep["id"], {"version": keep["version"], "title": "Ship the fix"})
    got = get(api, f"tasks?brief=1&{query}&changed_after={first['cursor']}")
    assert [t["id"] for t in got["tasks"]] == [other["id"]] and got["gone"] == [keep["id"]]


def test_newest_and_oldest_page_by_when_each_task_was_made(api):
    """The side list's Newest and Oldest sorts: by created_at (a tie by id, a missing date first in Oldest, last in
    Newest), whatever each owner's queue rank says, the same order page by page as in one read."""
    product(api)
    made = [
        post(
            api, "tasks", {"title": f"Report {i}", "body": "x", "owner": ["ben", "cara"][i % 2], "pipeline": "product"}
        )
        for i in range(6)
    ]
    ids = [t["id"] for t in made]
    with api.app.state.store.transaction() as c:
        # made out of order, two at the same moment, one with no date; ranks that say otherwise
        for tid, when, rank in zip(
            ids,
            [
                "2026-11-03T00:00:00Z",
                "2026-11-01T00:00:00Z",
                "2026-11-05T00:00:00Z",
                None,
                "2026-11-03T00:00:00Z",
                "2026-11-04T00:00:00Z",
            ],
            [6, 5, 4, 3, 2, 1],
            strict=True,
        ):
            c.execute("UPDATE tasks SET created_at=?, rank=? WHERE id=?", (when, rank, tid))
    tie = sorted([ids[0], ids[4]])
    oldest = [ids[3], ids[1], *tie, ids[5], ids[2]]
    for sort, want in (("oldest", oldest), ("newest", oldest[::-1])):
        query = f"pipeline=product&status=open&sort={sort}&search=report"
        whole = read(api, query + "&limit=500")["tasks"]
        assert [t["id"] for t in whole] == want
        got, pages = every_page(api, query, limit=4)
        assert [t["id"] for t in got] == want and pages == [4, 2]
        got, _ = every_page(api, f"pipeline=product&status=open&sort={sort}", limit=1)
        assert [t["id"] for t in got] == want
    # the default stays the queue's: by rank
    queue = read(api, "pipeline=product&status=open&limit=500")["tasks"]
    assert [t["id"] for t in queue] == ids[::-1]


def test_a_missing_and_an_empty_created_at_page_as_one_key(api):
    """NULL and '' sort as the same key the page cursor carries: a page of one between them skips no row."""
    product(api)
    made = [
        post(api, "tasks", {"title": f"Note {i}", "body": "x", "owner": "ben", "pipeline": "product"}) for i in range(3)
    ]
    ids = sorted(t["id"] for t in made)
    with api.app.state.store.transaction() as c:
        # the lower id has no date, the higher an empty one: an order that tells NULL from '' puts the higher one first
        c.execute("UPDATE tasks SET created_at='' WHERE id=?", (ids[0],))
        c.execute("UPDATE tasks SET created_at=NULL WHERE id=?", (ids[1],))
    for sort, want in (("oldest", ids[:2]), ("newest", ids[:2][::-1])):
        got, pages = every_page(api, f"pipeline=product&status=open&sort={sort}", limit=1)
        dated = [t["id"] for t in got if t["id"] != ids[2]]
        assert dated == want and len(got) == 3 and pages == [1, 1, 1]


def test_a_page_start_is_taken_only_in_the_order_that_gave_it(api):
    """A made-order page start names its order: Newest's next_after is refused by Oldest and Finished, and theirs by
    Newest, rather than read as a place on the other side of the list."""
    product(api)
    for i in range(3):
        post(api, "tasks", {"title": f"Report {i}", "body": "x", "owner": "ben", "pipeline": "product"})
    starts = {}
    for sort in ("newest", "oldest", "queue"):
        starts[sort] = read(api, f"pipeline=product&status=open&sort={sort}&limit=1")["next_after"]
        assert starts[sort]
    done = post(api, "tasks", {"title": "Audit", "body": "x", "owner": "ben", "pipeline": "product"})
    post(api, f"tasks/{done['id']}/move", {"to": "done", "why": "Finished."})
    post(api, "tasks", {"title": "Audit 2", "body": "x", "owner": "ben", "pipeline": "product"})
    starts["finished"] = read(api, "pipeline=product&status=open,done&sort=finished&limit=1")["next_after"]
    assert starts["finished"]
    for sort, start in starts.items():
        for other in ("newest", "oldest", "finished", "queue"):
            if other != sort:
                get(api, f"tasks?pipeline=product&status=open&sort={other}&after={start}", expected=422)
        assert read(api, f"pipeline=product&status=open,done&sort={sort}&after={start}")["tasks"] is not None


@pytest.mark.parametrize(
    "bad",
    [
        "sort=priority-later",
        "sort=newest&after=WzAsMSwiYSIsImIiXQ",
        "after=nonsense",
        "after=WzEsMl0",
        "sort=finished&after=WzAsMSwiYSIsImIiXQ",
        "due=tomorrow",
        "after=WzBd&offset=3",
    ],
)
def test_a_bad_page_start_or_filter_is_refused(api, bad):
    get(api, "tasks?" + bad, expected=422)


def test_a_task_with_no_created_date_is_still_reached_page_by_page(api):
    product(api)
    made = [
        post(api, "tasks", {"title": f"Report {i}", "body": "x", "owner": "ben", "pipeline": "product"})
        for i in range(4)
    ]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET created_at=NULL, rank=NULL WHERE id IN (?, ?)", (made[1]["id"], made[2]["id"]))
    whole = read(api, VIEW + "&search=report&limit=500")["tasks"]
    got, pages = every_page(api, VIEW + "&search=report", limit=1)
    assert [t["id"] for t in got] == [t["id"] for t in whole] and len(got) == 4 and pages == [1, 1, 1, 1]


def test_waiting_on_a_private_blocker_matches_only_for_someone_who_may_open_it(api):
    """The Waiting on filter reads each wait as the board says it to the reader (waiting_on.unnamed): a blocker the
    reader may not open is said without its id, so its id never matches for them."""
    product(api)
    blocked = post(api, "tasks", {"title": "Ship the importer", "owner": "ben", "pipeline": "product"})
    secret = post(api, "tasks", {"title": "Secret blocker", "owner": "ben", "pipeline": "product", "private": True})
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO task_relations (from_task, to_task, kind, created_by, created_at) VALUES (?,?,?,?,?)",
            (blocked["id"], secret["id"], "depends_on", "human:ana", H.now()),
        )
    query = "pipeline=product&status=open&turn=" + urllib.parse.quote(secret["id"])
    assert [t["id"] for t in read(api, query)["tasks"]] == [blocked["id"]]
    assert [t["id"] for t in read(api, query, token="cara-test")["tasks"]] == []


PALETTE = "rank=search&limit=50&search="


def numbered(api, task, number):
    """`task` numbered `number` (the test pipeline has no prefix, so it numbers none)."""
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET number=? WHERE id=?", (number, task["id"]))
    return number


def palette(api, words, token="ana-test"):
    return [t["title"] for t in read(api, PALETTE + urllib.parse.quote(words), token=token)["tasks"]]


def test_the_palette_ranks_open_tasks_first_then_number_title_prefix_words_and_request(api, monkeypatch):
    """rank=search orders on the server before the page is cut: open (snoozed too) before done and closed, and in each
    an exact #number, the exact title, a title prefix, a word in the title or labels, then a match in the request. A
    query the index matches widely reads requests task by task and finds the same."""
    from backend import thread_search

    product(api)

    def task(title, body=None, **more):
        more |= {"body": body} if body else {}
        return post(api, "tasks", {"title": title, "owner": "ben", "pipeline": "product", **more})

    # Made worst match first, so the queue order alone would list them the other way round.
    long_request = "Rotate the deploy keys before Friday " + " ".join(f"k{i}x" for i in range(11))
    task("Unrelated chore", body=long_request)
    task("Fix the script", labels=["deploy"])
    task("Fix the deploy script")
    task("Deploy the web app")
    finished = task("Deploy")
    post(api, f"tasks/{finished['id']}/move", {"to": "done", "why": "Shipped."})
    closed = task("Deploy the docs")
    post(api, f"tasks/{closed['id']}/move", {"to": "closed", "why": "Not needed."})
    task("Deploy")
    snoozed = task("Deploy later")
    post(api, f"tasks/{snoozed['id']}/snooze", {"until": H.shift(H.now(), days=5)[:10]})

    ranked = [
        "Deploy",
        "Deploy the web app",
        "Deploy later",
        "Fix the script",
        "Fix the deploy script",
        "Unrelated chore",
        "Deploy",
        "Deploy the docs",
    ]
    for broad in (thread_search.BROAD, 0):
        monkeypatch.setattr(thread_search, "BROAD", broad)
        assert palette(api, "deploy") == ranked
        # A request word matches as a prefix, as message search does; the cut keeps the best.
        assert palette(api, "rotat keys") == ["Unrelated chore"]
        # Words past the sixteen the index is asked are checked on the request's text.
        assert palette(api, long_request) == ["Unrelated chore"]
        assert palette(api, long_request.replace("k10x", "k99x")) == []
    assert len(read(api, "rank=search&limit=2&search=deploy")["tasks"]) == 2

    # An exact #number comes before a title that merely holds the number.
    number = numbered(api, task("Target task"), 4242)
    task(f"Error {number} again")
    assert palette(api, f"#{number}")[:2] == palette(api, str(number))[:2] == ["Target task", f"Error {number} again"]


def test_the_palette_narrows_done_tasks_in_sql_and_reads_none_once_open_ones_fill_the_page(api, monkeypatch):
    """Done and Closed tasks are read only while the open ones leave the page room, and then narrowed in SQL first: a
    label, a number, a request, and a title SQLite cannot lower (a Kelvin sign Python lowers to k) still match."""
    from backend import task_match

    product(api)

    def task(title, body=None, status=None, **more):
        made = post(
            api,
            "tasks",
            {"title": title, "owner": "ben", "pipeline": "product", **more, **({"body": body} if body else {})},
        )
        if status:
            post(api, f"tasks/{made['id']}/move", {"to": status, "why": "Finished."})
        return made

    task("Kelvin open")
    task("\u212aelvin chart", status="done")
    task("Tidy up", status="closed", labels=["kelvinish"])
    numbered(api, task("Numbers", status="done"), 777)
    task("Something else", body="Kelvinator spec", status="done")
    task("Unrelated", status="done")
    assert palette(api, "kelvin") == ["Kelvin open", "\u212aelvin chart", "Tidy up", "Something else"]
    assert palette(api, "777") == ["Numbers"]
    asked = []
    monkeypatch.setattr(
        task_match, "text_sql", lambda c, found, real=task_match.text_sql: asked.append(1) or real(c, found)
    )
    assert [t["title"] for t in read(api, "rank=search&limit=1&search=kelvin")["tasks"]] == ["Kelvin open"]
    assert len(asked) == 1, "the done group is never read"


def test_the_palette_reads_the_request_index_only_when_a_task_is_left_past_the_title_hits(api, monkeypatch):
    """A search whose filters leave no task but its title hits never reads the messages' index."""
    from backend import thread_search

    product(api)
    post(api, "tasks", {"title": "Deploy", "owner": "ben", "pipeline": "product"})
    loads = []
    load = thread_search.Requests._load
    monkeypatch.setattr(thread_search.Requests, "_load", lambda self: loads.append(1) or load(self))
    assert palette(api, "deploy") == ["Deploy"] and loads == []
    assert read(api, PALETTE + "deploy&number=424242")["tasks"] == [] and loads == []
    post(api, "tasks", {"title": "Other", "body": "Deploy notes", "owner": "ben", "pipeline": "product"})
    assert palette(api, "deploy") == ["Deploy", "Other"] and loads == [1]


def test_the_board_search_keeps_its_queue_order_and_pages_without_rank(api):
    """Without rank the search is the board's: title, number and labels only, snoozed hidden by default, queue order
    and keyset pages unchanged."""
    product(api)
    made = [
        post(api, "tasks", {"title": title, "owner": "ben", "pipeline": "product", **more})
        for title, more in (
            ("Fix the deploy script", {}),
            ("Deploy", {}),
            ("Notes", {"body": "deploy steps"}),
            ("Deploy the web app", {}),
        )
    ]
    query = "pipeline=product&status=open&sort=queue&search=deploy"
    whole = [t["id"] for t in read(api, query + "&limit=500")["tasks"]]
    assert whole == [made[0]["id"], made[1]["id"], made[3]["id"]]
    got, pages = every_page(api, query, limit=1)
    assert [t["id"] for t in got] == whole and pages == [1, 1, 1]
    for bad in ("rank=other", "rank=search", "rank=search&search=x&after=WzBd", "rank=search&search=x&counts=stage"):
        get(api, "tasks?" + bad, expected=422)


def test_a_request_matches_only_where_the_reader_reads_the_task(api):
    """auth.task_sql first: a private task's request is no hit, and no miss either, for a teammate who may not read it."""
    product(api)
    post(api, "tasks", {"title": "Plan", "body": "Acquire zyzzyva corp", "owner": "ben", "pipeline": "product"})
    post(
        api,
        "tasks",
        {"title": "Quiet", "body": "Acquire zyzzyva holdings", "owner": "ben", "pipeline": "product", "private": True},
    )
    assert sorted(palette(api, "zyzzyva")) == ["Plan", "Quiet"]
    assert palette(api, "zyzzyva", token="cara-test") == ["Plan"]
    assert palette(api, "zyzzyva holdings", token="cara-test") == []


def test_a_task_counts_once_any_matching_request_is_readable_oldest_first(api):
    """Each matching request is decided by its own read check, oldest first: a later request the reader may not read
    never hides the readable one, and a task none of whose requests is readable is no hit."""
    from backend import task_match

    class Requests:
        def __init__(self, found):
            self.found = found

        def hit_batches(self, task_ids):
            yield [(tid, self.found[tid]) for tid in task_ids if tid in self.found]

    class Groups:
        rows = [("t1", "One", 1, "open"), ("t2", "Two", 2, "open"), ("t3", "Three", 3, "done")]

        def texts(self, done):
            return [row for row in self.rows if (row[3] != "open") == done]

        def rest(self, done, taken):
            return [row for row in self.texts(done) if row[0] not in taken]

    candidates = Groups()
    found = {"t1": ["m-old", "m-new"], "t2": ["m-hidden"], "t3": ["m-done"]}
    asked = []

    def readable(message_id):
        asked.append(message_id)
        return message_id != "m-new" and message_id != "m-hidden"

    with api.app.state.store.transaction() as c:
        match = task_match.Match(words=["globex"])
        got = task_match.ranked(c, match, "globex", candidates, 10, requests=Requests(found), readable=readable)
        assert got == ["t1", "t3"] and asked == ["m-old", "m-hidden", "m-done"]
        # A full page stops asking: the done task's request is never read.
        asked.clear()
        assert task_match.ranked(c, match, "globex", candidates, 1, requests=Requests(found), readable=readable) == [
            "t1"
        ]
        assert asked == ["m-old"]


def test_a_broad_request_search_reads_the_tasks_asked_in_order_up_to_its_budget(api, monkeypatch):
    """Past BROAD index matches, requests are read task by task in the order asked (open first in the palette), at most
    REQUEST_TASKS of them: chat matching the same words never takes a request's place, and the work stays bounded."""
    from backend import thread_search

    product(api)
    made = [
        post(api, "tasks", {"title": f"Task {i}", "body": f"Quokka plan {i}", "owner": "ben", "pipeline": "product"})
        for i in range(3)
    ]
    ids = [t["id"] for t in made]
    monkeypatch.setattr(thread_search, "BROAD", 0)
    with api.app.state.store.transaction() as c:
        assert [tid for tid, _ in thread_search.Requests(c, "quokka").hits(ids[::-1])] == ids[::-1]
        monkeypatch.setattr(thread_search, "REQUEST_TASKS", 2)
        assert [tid for tid, _ in thread_search.Requests(c, "quokka").hits(ids)] == ids[:2]


def test_the_palette_reads_a_batch_of_matching_requests_together_not_one_by_one(api):
    """Request-only hits are read a batch at a time inside the list's snapshot, with what their checks read: no
    message is read alone before its check, and a private task's request is still no hit for a teammate."""
    from backend.tests.helpers.task_privacy_reads import traced

    product(api)
    for i in range(4):
        post(
            api, "tasks", {"title": f"Item {i}", "body": f"Ship the wombat {i}", "owner": "ben", "pipeline": "product"}
        )
    post(
        api,
        "tasks",
        {"title": "Hush", "body": "Ship the wombat quietly", "owner": "ben", "pipeline": "product", "private": True},
    )
    titles, statements = traced(api, lambda: palette(api, "wombat"))
    assert sorted(titles) == ["Hush", "Item 0", "Item 1", "Item 2", "Item 3"]
    # A traced statement carries its values: one message read alone is `... FROM messages WHERE id='<its id>'`.
    alone = [s for s in statements if re.search(r"FROM messages WHERE id='[^']*'( AND|$)", " ".join(str(s).split()))]
    assert alone == [], alone
    assert sorted(palette(api, "wombat", token="cara-test")) == ["Item 0", "Item 1", "Item 2", "Item 3"]
