"""A task id a bot copies badly still works: a unique prefix resolves, an ambiguous one lists its
candidates, a one-character slip is suggested and never acted on, and none of it names a task the
caller may not see."""

from backend.tests.helpers.api import get, post  # noqa: F401  (fixtures)


def make(api, owner="ops", title="Write the report", token="ana-test"):
    return post(api, "tasks", {"owner": owner, "title": title, "body": "Do it."}, token=token)


def slip(ident, at=20):
    """The id with one character changed."""
    return ident[:at] + ("a" if ident[at] != "a" else "b") + ident[at + 1 :]


def renumber(api, old, new):
    c = api.app.state.store.connect()
    c.execute("PRAGMA foreign_keys=OFF")
    c.execute("UPDATE tasks SET id=? WHERE id=?", (new, old))
    c.commit()
    c.close()


def test_a_unique_prefix_reaches_the_task_and_listings_show_it(api):
    task = make(api)
    assert task["short_id"] == task["id"][:8]
    assert get(api, "tasks/" + task["short_id"])["task"]["id"] == task["id"]
    assert task["short_id"] in [t["short_id"] for t in get(api, "tasks")["tasks"]]
    mine = post(api, "tasks/" + task["id"][:12], {"version": task["version"], "note": "on it"})
    assert mine["id"] == task["id"] and mine["note"] == "on it"
    done = post(api, "tasks/" + task["id"][:12] + "/done", {"note": "Done.", "version": mine["version"]})
    assert done["id"] == task["id"] and done["status"] == "done"
    comment = post(api, f"tasks/{task['short_id']}/comments", {"text": "progress"})
    assert comment["comment"]["id"]
    post(api, f"tasks/{task['short_id']}/links", {"url": "https://example.com/x"})
    assert get(api, "tasks/" + task["id"])["task"]["links"]
    # Seven characters is too short to trust.
    get(api, "tasks/" + task["id"][:7], expected=404)


def test_tasks_the_caller_cannot_see_are_never_matched_or_named(api):
    private = make(api, owner="inbox", title="Review Ana's private mail")
    # Cara may not see the inbox bot: its task's prefix and near misses answer like an unknown id.
    for ident in (private["short_id"], slip(private["id"])):
        r = api.get("/api/v2/tasks/" + ident, headers={"Authorization": "Bearer cara-test"})
        assert r.status_code == 404 and r.json()["error"]["detail"] == "Task not found"
        assert "private mail" not in r.text
    # Ana may.
    assert get(api, "tasks/" + private["short_id"])["task"]["id"] == private["id"]
    # An ambiguous prefix does not count a task the caller cannot see.
    visible = make(api, title="Public one")
    renumber(api, visible["id"], "feedbee0-0000-4000-8000-000000000001")
    renumber(api, private["id"], "feedbee0-0000-4000-8000-000000000002")
    assert get(api, "tasks/feedbee0", token="cara-test")["task"]["title"] == "Public one"
    r = api.get("/api/v2/tasks/feedbee0", headers={"Authorization": "Bearer ana-test"})
    assert r.status_code == 409


def test_a_short_task_reference_seeks_the_id_index_and_treats_patterns_literally(api):
    task = make(api)
    auth = api.app.state.auth
    who = auth.authenticate({"authorization": "Bearer ana-test"})
    with api.app.state.store.read_transaction() as c:
        statements = []
        c.set_trace_callback(statements.append)
        try:
            assert auth.resolve_task(c, who, task["id"][:12].upper()) == task["id"]
        finally:
            c.set_trace_callback(None)
        lookup = next(sql for sql in statements if "FROM tasks WHERE id GLOB" in sql)
        plan = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + lookup)]
        assert any("SEARCH tasks" in r and "id>?" in r and "id<?" in r for r in plan), plan
    for pattern in ("*", "%3F", "%5B0-9a-f%5D"):
        get(api, "tasks/" + task["id"][:8] + pattern, expected=404)
