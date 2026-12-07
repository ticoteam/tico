"""Task page links keep both resources' read rules and invalidate the task's Pages section. A task is no place to pin
to (backend/cards.py): a pin there from before still lists its page, and goes with its link."""

from backend import events as E, file_library, hubdb as H
from backend.auth import Identity
from backend.tests.helpers.api import get, headers, post, restrict  # noqa: F401
from backend.tests.helpers.cards import legacy_pin, page as seeded_page, task
from backend.tests.helpers.files import publish, turn
from backend.tests.helpers.pages import page, read


def unlink(api, fid, tid):
    """Unlink the page from the task: an old pin of it there goes too."""
    params = {"target": "task:" + tid, "role": "related"}
    assert api.delete(f"/api/v2/pages/{fid}/links", params=params, headers=headers()).status_code == 200


def test_posting_a_comment_after_a_link_to_an_unreadable_page(api):
    tid = task(api, "human:ben", "Review the plan")
    _, attempt = turn(api, who="cara-test")
    fid = page(api, attempt, title="Private plan").json()["page"]["file_id"]
    comments_path = f"tasks/{tid}/comments"
    private_text = f"#/page/{fid}"
    linked = post(api, comments_path, {"text": private_text}, "cara-test")["comment"]
    assert linked["body"] == private_text
    assert read(api, fid, "ben-test").status_code == 404

    hidden = {"removed": True, "label": "A page you can't open"}
    assert hidden in get(api, comments_path, "ben-test")["comments"]

    text = "I can review the remaining items."
    posted = post(api, comments_path, {"text": text}, "ben-test")
    assert posted["comment"]["body"] == text
    assert posted["comment"]["sender_id"] == "human:ben"
    assert hidden in posted["comments"]
    assert fid not in str(posted)
    assert linked["id"] not in str(posted)
    saved = get(api, comments_path, "ben-test")["comments"]
    assert [row["id"] for row in saved if row.get("body") == text] == [posted["comment"]["id"]]


def test_task_read_access_is_required_for_listing_pinned_pages(api):
    tid = task(api, "bot:ops", "Restricted work")
    fid = seeded_page(api, "cpo")
    legacy_pin(api, "task:" + tid, "page:" + fid)
    assert [p["file_id"] for p in get(api, "pages?task=" + tid, "cara-test")["pages"]] == [fid]
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", people=["ana"])
    get(api, "pages?task=" + tid, "cara-test", expected=404)
    post(api, "pins", {"place": "task:" + tid, "item": "page:" + fid}, expected=404)


def test_task_page_listing_pages_over_filed_and_linked_pages_once(api):
    tid = task(api, "human:ben", "All project pages")
    _, attempt = turn(api)
    filed = page(api, attempt, name="filed.html", task=tid).json()["page"]["file_id"]
    wanted = {filed}
    for i in range(4):
        fid = page(api, attempt, name=f"linked-{i}.html").json()["page"]["file_id"]
        wanted.add(fid)
        legacy_pin(api, "task:" + tid, "page:" + fid)
    page(api, attempt, name="unlinked.html")
    found, cursor = [], ""
    while True:
        response = api.get(
            "/api/v2/pages", params={"task": tid, "limit": 2, "cursor": cursor}, headers=headers("ben-test")
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert "total" not in body and len(body["pages"]) <= 2
        found += [p["file_id"] for p in body["pages"]]
        if not body["has_more"]:
            break
        assert body["next_cursor"] and body["next_cursor"] != cursor
        cursor = body["next_cursor"]
    assert len(found) == len(set(found)) == 5 and set(found) == wanted


def test_page_search_filters_before_its_candidate_cap_and_supports_title_fallback(api, monkeypatch):
    _, attempt = turn(api)
    fid = page(api, attempt, title="Weekly plan").json()["page"]["file_id"]
    doc = publish(api, attempt, name="Weekly plan.md", text="Weekly plan").json()["file"]["id"]
    monkeypatch.setattr(file_library, "SCAN_MAX", 1)
    for fallback in (False, True):
        if fallback:
            monkeypatch.setattr(file_library, "has_fts", lambda c: False)
        assert [r["id"] for r in get(api, "files/search?q=Weekly&kind=page", "ben-test")["results"]] == [fid]
        assert [r["id"] for r in get(api, "files/search?q=Weekly&kind=document", "ben-test")["results"]] == [doc]
    get(api, "files/search?q=Weekly&kind=everything", "ben-test", expected=422)


def test_a_legacy_task_pin_and_its_unlink_invalidate_only_task_places_without_page_metadata(api):
    tid = task(api, "human:ben", "Read the linked page")
    fid = seeded_page(api, "inbox", "Private page title")
    store, auth = api.app.state.store, api.app.state.auth
    with store.read() as c:
        cursor = E.latest(c)
    legacy_pin(api, "task:" + tid, "page:" + fid)
    with store.read() as c:
        rows = c.execute("SELECT topic,kind,subject_id FROM changes WHERE seq>?", (cursor,)).fetchall()
        assert [tuple(r) for r in rows] == [("tasks", "files", tid)]
        events, cursor, _, _ = E.read(
            c,
            auth,
            Identity("human:cara", "human"),
            cursor,
            topics=("tasks",),
            task_views=lambda rows, *_: [{"id": row["id"]} for row in rows],
        )
        assert len(events) == 1
        assert events[0][1] == "tasks" and events[0][2]["kind"] == "files"
        assert events[0][2]["kinds"] == ["files"]
        assert fid not in str(events) and "Private page title" not in str(events)
    unlink(api, fid, tid)
    with store.read() as c:
        assert [tuple(r) for r in c.execute("SELECT topic,kind,subject_id FROM changes WHERE seq>?", (cursor,))] == [
            ("tasks", "files", tid)
        ]
        cursor = E.latest(c)
    pin = post(api, "pins", {"place": "bot:ops", "item": "page:" + fid})
    assert api.delete("/api/v2/pins/" + pin["id"], headers=headers()).status_code == 200
    with store.read() as c:
        assert not c.execute("SELECT 1 FROM changes WHERE seq>? AND topic='tasks'", (cursor,)).fetchone()


def test_task_updates_in_a_batch_preserve_legacy_pin_insert_and_delete_invalidations(api):
    tid = task(api, "human:ben", "Read the linked page")
    fid = seeded_page(api, "inbox", "Private page title")
    store, auth = api.app.state.store, api.app.state.auth
    with store.read() as c:
        cursor = E.latest(c)
    legacy_pin(api, "task:" + tid, "page:" + fid)
    for action in ("insert", "delete"):
        if action == "delete":
            unlink(api, fid, tid)
        with store.transaction() as c:
            c.execute("UPDATE tasks SET title=? WHERE id=?", ("After " + action, tid))
            c.execute("UPDATE tasks SET body='Updated details' WHERE id=?", (tid,))
        with store.read() as c:
            events, cursor, _, _ = E.read(
                c,
                auth,
                Identity("human:cara", "human"),
                cursor,
                topics=("tasks",),
                task_views=lambda rows, *_: [{"id": row["id"]} for row in rows],
            )
        assert len(events) == 1 and events[0][1] == "tasks"
        assert events[0][2]["id"] == tid and events[0][2]["kind"] == "update"
        assert events[0][2]["kinds"] == ["files", "update"]
        assert fid not in str(events) and "Private page title" not in str(events)
