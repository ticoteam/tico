"""Service keys: another system files, updates, closes and reopens its tasks with one, and reaches nothing else."""

import threading
from concurrent.futures import ThreadPoolExecutor

from backend.store import H
from backend.tests.helpers.api import get, headers, post  # noqa: F401  (the api fixture)


def inbound(api, secret, expected=200, **body):
    r = api.post("/api/v2/inbound/tasks", json=body, headers={"Authorization": "Bearer " + secret})
    assert r.status_code == expected, r.text
    return r.json()


def test_one_task_per_piece_of_work_whatever_order_the_calls_come_in(api):
    secret = post(api, "service-keys", {"label": "Billing backend"})["key"]
    # Done over there before any task existed: nothing is filed.
    assert inbound(api, secret, key="report-40", close=True) == {"task": None, "created": False, "changed": False}
    work = {
        "key": "report-41",
        "owner": "ben@acme.example",
        "title": "Review the weekly report for Acme",
        "body": "The report is ready.",
    }
    first = inbound(api, secret, **work)
    assert set(first["task"]) == {"id"}
    task = get(api, "tasks/" + first["task"]["id"])["task"]
    assert first["created"] and (task["owner_id"], task["requester_id"]) == ("human:ben", "keeper")
    # The other system's words are the task's request, its first message, with Tico's line naming the key.
    assert task["request"]["text"] == "The report is ready.\n\n_Filed by Billing backend (service key)._"
    again = inbound(api, secret, **work)
    assert (again["task"]["id"], again["created"], again["changed"]) == (task["id"], False, False)
    # Another piece of work may share the title and the owner: the pair is what makes it one task.
    other = inbound(api, secret, **{**work, "key": "report-42"})
    assert other["created"] and other["task"]["id"] != task["id"]
    changed = inbound(api, secret, key="report-41", body="The report is ready. Two charts moved.", labels=["reports"])
    assert changed["changed"] and changed["task"] == {"id": task["id"]}
    updated = get(api, "tasks/" + task["id"])["task"]
    assert updated["labels"] == ["reports"]
    with api.app.state.store.read() as c:  # new words are said on the task (it has no description to rewrite)
        assert "The report is ready. Two charts moved." in H.task_words(c, task["id"])
    closed = inbound(api, secret, key="report-41", close=True, note="Approved in billing.")
    assert closed["changed"] and get(api, "tasks/" + task["id"])["task"]["status"] == "closed"
    assert not inbound(api, secret, key="report-41", close=True)["changed"]
    reopened = inbound(api, secret, key="report-41", owner="human:cara")
    assert reopened["changed"] and reopened["task"] == {"id": task["id"]}
    updated = get(api, "tasks/" + task["id"])["task"]
    assert (updated["status"], updated["owner_id"]) == ("open", "human:cara")
    inbound(api, secret, 422, key="report-43", owner="nobody@acme.example", title="Review the report", body="x")
    with api.app.state.store.read() as c:
        used = c.execute("SELECT COUNT(*) FROM events WHERE action='service_key.use'").fetchone()[0]
    assert used == 8  # every call that was answered, including the ones that changed nothing


def test_create_only_files_once_and_never_touches_what_people_did_since(api):
    secret = post(api, "service-keys", {"label": "Billing backend"})["key"]
    work = {"owner": "human:ben", "title": "Review the weekly report for Acme", "body": "The report is ready."}
    inbound(api, secret, 422, key="report-50", create_only=True, close=True)
    inbound(api, secret, 422, key="report-50", create_only=True)  # nothing to file it from

    line = threading.Barrier(2)

    def send(_):
        line.wait(10)
        return inbound(api, secret, key="report-50", create_only=True, **work)

    with ThreadPoolExecutor(2) as pool:
        lost, won = sorted(pool.map(send, range(2)), key=lambda answer: answer["created"])
    task_id = won["task"]["id"]
    untouched = {"task": {"id": task_id}, "created": False, "changed": False}
    assert won == {"task": {"id": task_id}, "created": True, "changed": True} and lost == untouched

    def saved():
        with api.app.state.store.read() as c:
            history = c.execute("SELECT COUNT(*) FROM history_events WHERE subject_id=?", (task_id,)).fetchone()[0]
            return dict(H.task(c, task_id)), H.task_words(c, task_id), H.task_links(c, task_id), history

    other = {
        **work,
        "title": "Another title",
        "body": "Other words.",
        "labels": ["late"],
        "due": "2027-01-01T00:00:00Z",
    }
    other["links"] = ["https://app.acme.example/reports/50"]
    for change, *to in ((H.task_reassign, "human:cara"), (H.task_close,)):  # given to someone else, then closed too
        with api.app.state.store.transaction() as c:
            change(c, H.TICO_ACTOR, task_id, *to, "Handled.")
        before = saved()
        assert inbound(api, secret, key="report-50", create_only=True, **other) == untouched
        assert saved() == before
    assert (before[0]["owner_id"], before[0]["status"]) == ("human:cara", "closed")
    # Without it a call still makes the task match, as ever.
    assert inbound(api, secret, key="report-50", **work)["changed"]
    after = saved()[0]
    assert (after["owner_id"], after["status"]) == ("human:ben", "open")


def test_a_service_key_reaches_nothing_else_and_a_revoked_one_nothing_at_all(api):
    post(api, "service-keys", {"label": "Mine"}, token="cara-test", expected=403)  # a member
    made = post(api, "service-keys", {"label": "Billing backend"}, token="ben-test")  # an admin
    listed = get(api, "service-keys")["keys"]
    assert [k["id"] for k in listed] == [made["id"]] and made["key"] not in str(listed)
    sk = {"Authorization": "Bearer " + made["key"]}
    from backend.tests.helpers.sql import query as sql_query

    for method, path in (("get", "/api/v2/tasks"), ("get", "/api/v2/history")):
        r = api.request(method.upper(), path, headers=sk)
        assert r.status_code == 403, path
    # A person's session or personal token is not a service key, and guarded SQL never shows a key's hash.
    token = post(api, "me/tokens", {"label": "script"})["token"]
    for person in (headers(), headers(token)):
        assert api.post("/api/v2/inbound/tasks", json={"key": "x", "close": True}, headers=person).status_code == 403
    sql_query(api, "SELECT key_hash FROM service_keys", expected=422)
    post(api, "service-keys/" + made["id"] + "/revoke", {})
    assert api.post("/api/v2/inbound/tasks", json={"key": "x", "close": True}, headers=sk).status_code == 401


def test_private_work_is_neither_returned_nor_changed_by_its_service_key(api):
    secret = post(api, "service-keys", {"label": "Reports"})["key"]
    task = inbound(api, secret, key="report", owner="human:ben", title="Review the report", body="Please review.")[
        "task"
    ]
    with api.app.state.store.transaction() as c:
        # Privacy belongs to the separate task gate; the service boundary tolerates older schemas.
        if "private" not in {r[1] for r in c.execute("PRAGMA table_info(tasks)")}:
            c.execute("ALTER TABLE tasks ADD COLUMN private INTEGER NOT NULL DEFAULT 0")
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (task["id"],))
        before = dict(c.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone())
    changes = ({"body": "Overwrite", "owner": "human:cara"}, {"close": True}, {"due": "2027-01-01T00:00:00Z"})
    for body in ({}, *changes):
        refused = inbound(api, secret, 403, key="report", **body)
        assert "Please review" not in str(refused)
    # A retry that changes nothing is told the id it already has, and no more.
    retried = inbound(api, secret, key="report", create_only=True, owner="human:cara", body="Overwrite")
    assert retried == {"task": {"id": task["id"]}, "created": False, "changed": False}
    with api.app.state.store.read() as c:
        assert dict(c.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()) == before


def test_mint_shows_the_secret_once_without_persisting_it_in_the_retry_cache(api):
    same_headers = headers()
    made = api.post("/api/v2/service-keys", json={"label": "Reports"}, headers=same_headers).json()
    retry = api.post("/api/v2/service-keys", json={"label": "Reports"}, headers=same_headers)
    assert retry.status_code == 200, retry.text
    assert retry.json()["id"] == made["id"] and "key" not in retry.json()
    with api.app.state.store.read() as c:
        for table in ("service_keys", "idempotency", "events"):
            assert made["key"] not in str([tuple(r) for r in c.execute("SELECT * FROM " + table)])


def test_an_update_key_checks_starts_and_follows_an_update_and_reaches_nothing_else(api, monkeypatch):
    import httpx
    from backend import releases

    calls = []

    def network(request):
        calls.append((request.method, request.url.path))
        if request.url.host == "updater":
            return httpx.Response(200, json={"state": "pulling", "from": "0.6.450", "to": "0.6.451", "message": ""})
        return httpx.Response(
            200, json={"tag_name": "v0.6.451", "html_url": "", "published_at": "", "name": "v0.6.451"}
        )

    monkeypatch.setattr(releases, "CHECKER", releases.Checker())
    monkeypatch.setattr(releases, "TRANSPORT", httpx.MockTransport(network))
    monkeypatch.setenv("TICO_UPDATE_CHECK", "on")
    monkeypatch.setenv("TICO_RELEASES_URL", "https://releases.acme.example/latest")
    monkeypatch.setenv("TICO_UPDATER_URL", "http://updater:9000")
    monkeypatch.setenv("TICO_VERSION", "0.6.450")
    # Only the owner makes one: only the owner updates the install.
    post(api, "service-keys", {"label": "Release bot", "scope": "update"}, token="ben-test", expected=403)
    made = post(api, "service-keys", {"label": "Release bot", "scope": "update"})
    assert made["scope"] == "update"
    assert {k["id"]: k["scope"] for k in get(api, "service-keys")["keys"]} == {made["id"]: "update"}
    sk = {"Authorization": "Bearer " + made["key"]}
    assert api.post("/api/v2/system/update/check", headers=sk).json()["latest"] == "0.6.451"
    started = api.post("/api/v2/system/update", json={"version": "v0.6.451"}, headers=sk)
    assert started.status_code == 200 and started.json()["state"] == "pulling"
    status = api.get("/api/v2/system/update", headers=sk).json()
    assert status["to"] == "0.6.451" and status["running"] == "0.6.450" and isinstance(status["computers"], dict)
    assert ("POST", "/update") in calls
    with api.app.state.store.read() as c:
        started_by = c.execute("SELECT actor FROM events WHERE action='system.update.started'").fetchone()[0]
    assert started_by == "service:" + made["id"]
    assert api.get("/healthz").status_code == 200
    for method, path in (("get", "/api/v2/tasks"), ("post", "/api/v2/inbound/tasks"), ("get", "/api/v2/credentials")):
        r = api.request(method.upper(), path, headers=sk, json={} if method != "get" else None)
        assert r.status_code == 403, path
    # A tasks key does not reach the updater.
    tasks_key = {"Authorization": "Bearer " + post(api, "service-keys", {"label": "Billing"})["key"]}
    for method, path in (("post", "/api/v2/system/update"),):
        assert api.request(method.upper(), path, headers=tasks_key, json={"version": "0.2.0"}).status_code == 403
    post(api, "service-keys/" + made["id"] + "/revoke", {})
    assert api.get("/api/v2/system/update", headers=sk).status_code == 401


def test_a_key_made_with_a_personal_token_ends_with_that_token(api):
    token = post(api, "me/tokens", {"label": "release script"})
    made = post(api, "service-keys", {"label": "Release Owner", "scope": "update"}, token=token["token"])
    listed = {k["id"]: k for k in get(api, "service-keys")["keys"]}[made["id"]]
    assert (listed["made_with_token"], listed["token_label"]) == (token["id"], "release script")
    update = {"Authorization": "Bearer " + made["key"]}
    assert api.get("/api/v2/system/update", headers=update).status_code == 200
    post(api, "me/tokens/" + token["id"] + "/revoke", {})
    assert api.get("/api/v2/system/update", headers=update).status_code == 401


def test_a_later_call_reopens_reassigns_edits_and_closes_through_the_task_calls(company):
    from types import SimpleNamespace

    from backend import service_keys as SK
    from backend.store import H

    def call(**fields):
        base = {"owner": None, "body": None, "labels": None, "due": None, "links": [], "close": False, "note": None}
        return SimpleNamespace(**{**base, **fields})

    with company.transaction() as c:
        task_id = H.task_create(c, H.TICO_ACTOR, "Review the report", "Please review.", "human:ben", lint=False)["id"]
        H.task_close(c, H.TICO_ACTOR, task_id, "Approved in billing.")
        assert SK._apply(c, call(owner="human:cara", body="Two charts moved."), H.task(c, task_id), "", "Billing")
        row = H.task(c, task_id)
        assert (row["status"], row["owner_id"]) == ("open", "human:cara")
        assert "Two charts moved." in H.task_words(c, task_id)  # said on the task, not a rewritten description
        kinds = [
            r[0] for r in c.execute("SELECT kind FROM history_events WHERE subject_id=? ORDER BY rowid", (task_id,))
        ]
        assert "reassign" in kinds and kinds.count("move") >= 3  # filed, closed, reopened: each a move
        assert not SK._apply(c, call(owner="human:cara"), H.task(c, task_id), "", "Billing")  # nothing differs
        assert SK._apply(c, call(close=True, note="Done in billing."), H.task(c, task_id), "", "Billing")
        assert H.task(c, task_id)["status"] == "closed"


def test_an_update_key_reads_each_routes_speed_since_the_release_and_no_other_metrics(api, monkeypatch):
    import json
    import time

    from backend import flight

    monkeypatch.setenv("TICO_VERSION", "0.2.0")
    now = int(time.time())
    since = (now - 30 * 60) // 60 * 60 + 25  # mid-minute, as a start is
    with api.app.state.store.transaction() as c:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(since)) + ".000000Z"
        history = [{"version": "0.1.0", "since": "2026-01-01T00:00:00Z"}, {"version": "0.2.0", "since": stamp}]
        c.execute("INSERT OR REPLACE INTO registry_metadata VALUES('release-history',?)", (json.dumps(history),))
    with flight.tables(api.app.state.store, write=True) as c:
        # Before the release (hours before, as when its last hour was quiet), the minute it started in (part old, part
        # new: in neither window), in its warm-up (left out), and after it.
        for at, ms in ((since - 5 * 3600, 100.0), (since, 7000.0), (since + 60, 9000.0), (since + 600, 400.0)):
            hist = {}
            for _ in range(40):
                flight._add(hist, ms)
            c.execute(
                "INSERT INTO flight_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (at // 60 * 60, 60, "GET /api/v2/tasks", "human", 40, 0, 1, ms * 40, ms, ms, ms, json.dumps(hist)),
            )
    key = {"Authorization": "Bearer " + post(api, "service-keys", {"label": "Release bot", "scope": "update"})["key"]}
    got = api.get(flight.SPEED_PATH, headers=key)
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["release"] == "0.2.0" and body["since"] == since and body["base"] == "0.1.0"
    assert "baseline" not in body and "flight_db" not in body
    (row,) = body["routes"]
    assert row == {
        "route": "GET /api/v2/tasks",  # route templates and timings, never who asked
        "before": {"n": 40, "p50": row["before"]["p50"], "p95": row["before"]["p95"]},
        "after": {"n": 40, "p50": row["after"]["p50"], "p95": row["after"]["p95"]},
    }
    for mark in ("p50", "p95"):
        assert 100 <= row["before"][mark] < 130 and 400 <= row["after"][mark] < 500
    assert api.get(flight.SPEED_PATH + "?base=v0.1.0", headers=key).json()["base"] == "0.1.0"
    unknown = api.get(flight.SPEED_PATH + "?base=0.0.9", headers=key).json()
    # One response, compared with its own clock: a second request may land in the next second.
    assert unknown == {
        "release": "0.2.0",
        "since": None,
        "now": unknown["now"],
        "base": None,
        "routes": [],
        "baseline": "empty",  # no window to compare against, said outright
    }
    assert api.get("/api/v2/system/metrics", headers=key).status_code == 403
    tasks_key = {"Authorization": "Bearer " + post(api, "service-keys", {"label": "Billing"})["key"]}
    assert api.get(flight.SPEED_PATH, headers=tasks_key).status_code == 403
    assert api.get(flight.SPEED_PATH, headers=headers("cara-test")).status_code == 403
    for admin in ("ana-test", "ben-test"):
        assert api.get(flight.SPEED_PATH, headers=headers(admin)).status_code == 200
