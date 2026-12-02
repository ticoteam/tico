"""GET /api/v2/tasks/{tid} reads what a task holds (its comments and their runs' steps, its history, its child tasks) and
the company's bots in batches, so the statements it takes do not grow with how many of those there are."""

import contextlib

import pytest

from backend import task_privacy
from backend.tests.helpers import api as T
from backend.tests.helpers.api_app import api_client
from backend.tests.helpers.api import assign, claim, post, ready, runner  # noqa: F401  (the api fixture)
from backend.tests.helpers.participants_audience import on_roster
from backend.tests.helpers.task_detail_queries import build


def page_statements(api, monkeypatch, tid, token, query="", work=None):
    """The task page as `token` gets it, and how many statements it ran. Each request starts from cold roster and row
    caches. `work`: a list that gets one entry per thousand SQLite VM steps those statements took."""
    from backend.tests.helpers.statement_scope import belongs, measuring, recorder

    store, seen = api.app.state.store, []

    def stepped():
        if work is not None and belongs(seen):
            work.append(1)
        return 0

    store.roster_rows = {}
    store.row_cache = type(store.row_cache)()

    def traced(opened):
        @contextlib.contextmanager
        def borrowed(*args, **kwargs):
            with opened(*args, **kwargs) as c:
                c.set_trace_callback(recorder(seen))
                c.set_progress_handler(stepped, 1000)
                try:
                    yield c
                finally:
                    c.set_trace_callback(None)
                    c.set_progress_handler(None, 0)

        return borrowed

    with monkeypatch.context() as patched:
        for name in ("read", "read_transaction", "transaction"):
            patched.setattr(store, name, traced(getattr(store, name)))
        with measuring(seen):
            response = api.get(f"/api/v2/tasks/{tid}{query}", headers=T.headers(token))
    assert response.status_code == 200, response.text
    return response.json(), len(seen)


def test_the_task_page_takes_the_same_statements_however_many_of_each_it_holds(tmp_path, monkeypatch):
    """One small and one big install, every dimension growing at once: comments and their steps, people's comments
    naming child tasks, history events, child tasks and bots in the company."""
    small = {"comments": 2, "people_comments": 2, "events": 2, "children": 2, "bots": 5}
    big = {"comments": 12, "people_comments": 12, "events": 30, "children": 12, "bots": 40}
    counted = {}
    for name, scale in (("small", small), ("big", big)):
        (tmp_path / name).mkdir()
        install = api_client(tmp_path / name, None)
        api = next(install)
        try:
            tid = build(api, **scale)
            for reader in ("cara-test", "ana-test"):
                _, counted[(name, reader)] = page_statements(api, monkeypatch, tid, reader)
        finally:
            install.close()
    for reader in ("cara-test", "ana-test"):
        few, many = counted[("small", reader)], counted[("big", reader)]
        assert few > 0 and many > 0, (reader, few, many)
        assert many - few <= 4, (
            f"GET /api/v2/tasks/{{tid}} as {reader} takes {many} statements with {big} against {few} with "
            f"{small}: a read runs once per item again instead of once for the whole page. Batch it with "
            "task_privacy.prime_references before the per-row checks (see backend/turns.py annotate)."
        )


def test_priming_the_task_reads_does_not_change_the_page(api, monkeypatch):
    """The batched lookups only warm what the per-row checks read: the page is the same with them switched off."""
    tid = build(api, comments=3, people_comments=2, events=4, children=3)
    batched, _ = page_statements(api, monkeypatch, tid, "cara-test")
    with monkeypatch.context() as patched:
        patched.setattr(task_privacy, "prime_references", lambda c, values: None)
        unbatched, _ = page_statements(api, monkeypatch, tid, "cara-test")
    assert batched == unbatched
    assert len(batched["comments"]) >= 5 and any(m.get("run") for m in batched["comments"])


# What the full read adds and `view=detail` leaves out: the web's task page reads them elsewhere or never shows them.
LEFT_OUT = {"comments", "messages", "has_more", "next_before", "runs", "execution", "comment_to"}
LEFT_OUT |= {"comment_delivery", "waiting_for"}


def test_the_detail_view_reads_the_task_alone(api, monkeypatch):
    """`view=detail` answers the task page's fields as the full read does, own_thread included, without reading the
    comments and their runs' steps, the room's messages or the task's runs: far fewer statements on a busy task."""
    from backend import task_actions_routes

    tid = build(api, comments=12, people_comments=12, events=30, children=12)
    full_work, detail_work = [], []
    full, full_count = page_statements(api, monkeypatch, tid, "cara-test", work=full_work)
    with monkeypatch.context() as patched:

        def unread(*args, **kwargs):
            raise AssertionError("view=detail read what it leaves out")

        patched.setattr(task_actions_routes.turn_work, "annotate", unread)
        patched.setattr(task_actions_routes.privacy, "page", unread)
        patched.setattr(task_actions_routes, "task_runs", unread)
        patched.setattr(task_actions_routes, "task_execution", unread)
        detail, detail_count = page_statements(api, monkeypatch, tid, "cara-test", "?view=detail", detail_work)
    assert full["comments"] and full["messages"] and full["runs"], full
    assert detail["comments"] == detail["messages"] == detail["runs"] == [] and detail["has_more"] is False
    assert {k: v for k, v in detail.items() if k not in LEFT_OUT} == {
        k: v for k, v in full.items() if k not in LEFT_OUT
    }
    counts = {"statements": (full_count, detail_count), "kVM steps": (len(full_work), len(detail_work))}
    assert detail_count < full_count and len(detail_work) * 2 <= len(full_work), counts


def test_own_thread_says_what_the_thread_read_says(api):
    """own_thread is true exactly when GET /api/v2/threads/{cid} names this task: the task page opens its chat on it
    without reading the thread first. A task filed in another's thread is not its own."""
    tid = build(api)
    task = api.get(f"/api/v2/tasks/{tid}", headers=T.headers("ana-test")).json()
    cid = task["task"]["conversation_id"]
    room = api.get(f"/api/v2/threads/{cid}", headers=T.headers("ana-test")).json()
    assert task["own_thread"] is (room["task_id"] == tid)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET task_id=NULL WHERE id=?", (cid,))
    for query in ("", "?view=detail"):
        again = api.get(f"/api/v2/tasks/{tid}{query}", headers=T.headers("ana-test")).json()
        assert again["own_thread"] is False, query


def test_the_run_line_alone_is_the_task_pages_own(api):
    """GET /api/v2/tasks/{tid}/execution, which the task page reads as a run's steps come in, answers the page's own
    `execution` while the run works and once it ends, to whoever may read the task, and nothing to anyone else."""
    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    tid = post(api, "tasks", {"owner": "ops", "title": "Watch the run", "body": "Do it."})["id"]
    aid = claim(api, machine)["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "t1"}, machine["token"])
    steps = [{"seq": 1, "kind": "tool", "payload": {"tool": "Read", "item_id": "r1", "status": "started"}}]
    steps.append({"seq": 2, "kind": "message", "payload": {"text": "Reading the spec.", "final": False}})
    post(api, f"attempts/{aid}/events", {"events": steps}, machine["token"])

    def both(token):
        page = api.get(f"/api/v2/tasks/{tid}", headers=T.headers(token))
        alone = api.get(f"/api/v2/tasks/{tid}/execution", headers=T.headers(token))
        return page, alone

    page, alone = both("ana-test")
    assert page.status_code == alone.status_code == 200, (page.text, alone.text)
    working = page.json()["execution"]
    assert working and working["state"] == "running" and working["parts"], working
    assert alone.json() == {"execution": working}
    post(api, f"attempts/{aid}/complete", {"outcome": "completed", "text": "Done.", "last_seq": 2}, machine["token"])
    page, alone = both("ana-test")
    assert alone.json() == {"execution": page.json()["execution"]}
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (tid,))
    on_roster(api, "eve")
    page, alone = both("eve-test")
    assert page.status_code == alone.status_code and page.status_code in (403, 404), (page.text, alone.text)
