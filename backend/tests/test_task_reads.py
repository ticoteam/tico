"""Task lists that cost only what changed (backend/task_reads.py): a delta read from a cursor says
what changed and what left, never naming a task the reader could not have seen; a stale cursor
resets; an unchanged full read is a 304."""

import base64
import json
import time
import uuid

from backend import events as E
from backend import hubdb_reads
from backend.auth import Identity
from backend import hubdb as H
from backend import task_reads
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, headers, post, restrict  # noqa: F401
from backend.tests.helpers.status_reads import page as status_page

ACTIVE = "status=open"


def tasks(api, query, token="ana-test"):
    return get(api, "tasks?" + query, token=token)


def delta(api, query, cursor, token="ana-test"):
    return tasks(api, f"{query}&changed_after={cursor}", token=token)


def test_brief_rows_keep_side_stage_origins_and_omit_null_origins(api):
    pipeline = post(
        api,
        "pipelines/triage",
        {"name": "Triage", "stages": [{"name": "Review"}, {"name": "Rejected", "side": True}]},
    )["pipeline"]
    body = {"owner": "ana", "body": "Please review.", "pipeline": pipeline["id"]}
    main = post(api, "tasks", {**body, "title": "Review the draft"})
    side = post(api, "tasks", {**body, "title": "Review the outline"})
    post(api, f"tasks/{side['id']}/move", {"to": pipeline["stages"][1]["id"]})

    brief = {row["id"]: row for row in tasks(api, "pipeline=triage&brief=1")["tasks"]}
    assert "came_from" not in brief[main["id"]]
    assert brief[side["id"]]["came_from"] == {"id": pipeline["stages"][0]["id"], "name": "Review"}
    assert get(api, f"tasks/{main['id']}")["task"]["came_from"] is None


def test_full_task_reads_report_when_the_current_open_visit_started(api):
    pipeline = post(
        api,
        "pipelines/triage",
        {"name": "Triage", "stages": [{"name": "Review"}, {"name": "Rejected", "side": True}]},
    )["pipeline"]
    row = post(
        api,
        "tasks",
        {"owner": "ana", "title": "Review the draft", "body": "Please review.", "pipeline": pipeline["id"]},
    )
    path = f"tasks/{row['id']}"
    started = get(api, path)["task"]["stage_since"]
    post(api, f"{path}/move", {"to": pipeline["stages"][1]["id"]})
    with api.app.state.store.read() as c:
        (entered,) = c.execute(
            "SELECT entered_at FROM visits WHERE task_id=? AND left_at IS NULL", (row["id"],)
        ).fetchone()
    assert started and entered > started
    assert get(api, path)["task"]["stage_since"] == entered
    assert tasks(api, "pipeline=triage&brief=1")["tasks"][0]["stage_since"] == entered

    post(api, f"{path}/move", {"to": "done"})
    assert get(api, path)["task"]["stage_since"] is None
    post(api, f"{path}/move", {"to": "reopen", "why": "Review another revision."})
    assert get(api, path)["task"]["stage_since"] > entered
    post(api, f"{path}/move", {"to": "closed", "why": "The draft was withdrawn."})
    assert get(api, path)["task"]["stage_since"] is None


def test_a_delta_returns_what_changed_and_what_left(api):
    keep = post(api, "tasks", {"owner": "ben", "title": "Draft the agenda", "body": "Please."})
    finish = post(api, "tasks", {"owner": "ben", "title": "Book the room", "body": "Please."})
    trash = post(api, "tasks", {"owner": "ben", "title": "Order lunch", "body": "Please."})
    quiet = post(api, "tasks", {"owner": "ben", "title": "Print the badges", "body": "Please."})
    cursor = tasks(api, ACTIVE)["cursor"]
    assert delta(api, ACTIVE, cursor) == {"tasks": [], "gone": [], "cursor": cursor, "next_offset": None}

    post(api, "tasks/" + keep["id"], {"version": keep["version"], "title": "Draft the agenda today"})
    post(api, "tasks/" + finish["id"] + "/done", {"note": "Booked."})
    post(api, "tasks/" + trash["id"] + "/delete", {})
    got = delta(api, ACTIVE, cursor)
    assert [t["title"] for t in got["tasks"]] == ["Draft the agenda today"]
    assert sorted(got["gone"]) == sorted([finish["id"], trash["id"]])
    assert quiet["id"] not in str(got) and got["cursor"] != cursor
    # Nothing since the new cursor.
    assert delta(api, ACTIVE, got["cursor"])["tasks"] == []


def test_a_task_made_private_is_gone_only_for_who_could_see_it(api):
    shared = post(api, "tasks", {"owner": "ben", "title": "Review the launch copy", "body": "Please."})
    secret = post(
        api, "tasks", {"owner": "ben", "title": "Review the salary bands", "body": "Please.", "private": True}
    )
    before = tasks(api, ACTIVE, token="cara-test")
    cara, ana = before["cursor"], tasks(api, ACTIVE)["cursor"]
    assert shared["id"] in str(before) and secret["id"] not in str(before)

    post(api, "tasks/" + shared["id"], {"version": shared["version"], "private": True})
    post(api, "tasks/" + secret["id"], {"version": secret["version"], "title": "Review the salary bands now"})
    got = delta(api, ACTIVE, cara, token="cara-test")
    assert got["gone"] == [shared["id"]] and got["tasks"] == []
    assert secret["id"] not in str(got)
    # Its parties still get it, private and changed.
    ana = delta(api, ACTIVE, ana)
    assert {t["id"] for t in ana["tasks"]} == {shared["id"], secret["id"]} and ana["gone"] == []


def test_a_cursor_the_log_no_longer_covers_or_other_access_resets(api):
    old = tasks(api, ACTIVE, token="cara-test")["cursor"]
    post(api, "tasks", {"owner": "ben", "title": "Clear the old work", "body": "Please."})
    assert E.sweep(api.app.state.store, H.shift(H.now(), hours=E.KEEP_HOURS + 1)) > 0
    post(api, "tasks", {"owner": "ben", "title": "Plan the new work", "body": "Please."})
    got = delta(api, ACTIVE, old, token="cara-test")
    assert got["reset"] is True and got["tasks"] == [] and got["cursor"] != old
    assert delta(api, ACTIVE, "999999." + old.split(".")[1], token="cara-test")["reset"] is True
    assert delta(api, ACTIVE, "nonsense", token="cara-test")["reset"] is True
    # Access changed since the cursor (ops's activity closed to Cara): read in full.
    fresh = tasks(api, ACTIVE, token="cara-test")["cursor"]
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", people=["ana"])
    assert delta(api, ACTIVE, fresh, token="cara-test")["reset"] is True


def test_an_unchanged_full_read_is_a_304_until_a_task_or_a_grant_changes(api, time_machine):
    time_machine.move_to(time.time(), tick=False)
    task = post(api, "tasks", {"owner": "ops", "title": "Check the backups", "body": "Please."})

    def read(path, tag=None):
        return api.get("/api/v2/" + path, headers={**headers("cara-test"), **({"If-None-Match": tag} if tag else {})})

    for path in ("tasks?" + ACTIVE, "tasks/labels"):
        first = read(path)
        tag = first.headers["etag"]
        again = read(path, tag)
        assert again.status_code == 304 and again.content == b"" and again.headers["etag"] == tag, path

    path = "tasks?" + ACTIVE
    tag = read(path).headers["etag"]
    # Crossing a minute can refresh the ETag even while the answer stays unchanged.
    time_machine.shift(60)
    revalidated = read(path, tag)
    assert revalidated.status_code == 304 and revalidated.content == b""
    tag = revalidated.headers["etag"]
    assert read(path + "&brief=true", tag).status_code == 200  # another query, another tag
    post(api, "tasks/" + task["id"], {"version": task["version"], "title": "Check the backups twice"})
    changed = read("tasks?" + ACTIVE, tag)
    assert changed.status_code == 200 and "Check the backups twice" in changed.text
    tag = changed.headers["etag"]
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", people=["ana"])
    hidden = read("tasks?" + ACTIVE, tag)
    assert hidden.status_code == 200 and task["id"] not in hidden.text


def test_one_change_to_many_tasks_is_one_bulk_change_and_resets_lists(api):
    seed = post(api, "tasks", {"owner": "ben", "title": "Tag the launch work", "body": "Please."})
    store = api.app.state.store
    with store.transaction() as c:
        c.execute(
            "INSERT INTO tags(id,key,label,created_at,updated_at) VALUES('tg1','launch','Launch',?,?)",
            (H.now(), H.now()),
        )
        # A copy starts in no stage, as every new row does (tasks_enter_only).
        columns = [
            row[1]
            for row in c.execute("PRAGMA table_info(tasks)")
            if row[1] not in ("id", "number", "pipeline_id", "stage_id")
        ]
        for n in range(E.FAN_CAP + 1):
            c.execute(
                f"INSERT INTO tasks(id,{','.join(columns)}) SELECT ?,{','.join(columns)} FROM tasks WHERE id=?",
                (f"bulk{n}", seed["id"]),
            )
            c.execute("INSERT INTO task_tags(task_id,tag_id) VALUES(?, 'tg1')", (f"bulk{n}",))
    cursor = tasks(api, ACTIVE)["cursor"]
    with store.transaction() as c:
        before = E.latest(c)
        c.execute("UPDATE tags SET label='Launch week' WHERE id='tg1'")
        assert [tuple(r) for r in c.execute("SELECT topic, kind, subject_id FROM changes WHERE seq>?", (before,))] == [
            ("tasks", "bulk", None)
        ]
    assert delta(api, ACTIVE, cursor)["reset"] is True
    # The stream sends it as one event, not one per task.
    with store.read() as c:
        ana = Identity("human:ana", "owner", "ana@acme.example")
        sent, *_ = E.read(c, api.app.state.auth, ana, before, topics=("tasks",))
    assert [data for _, _, data in sent if data.get("bulk")] and len(sent) == 1


def test_a_bot_list_stays_304_when_only_other_tasks_change(api):
    mine = post(api, "tasks", {"owner": "ops", "title": "Check the backups", "body": "Please."})
    other = post(api, "tasks", {"owner": "assistant", "title": "Plan the offsite", "body": "Soon."})

    def read(tag=None):
        return api.get(
            "/api/v2/tasks?owner=ops&status=open&brief=true",
            headers={**headers("ana-test"), **({"If-None-Match": tag} if tag else {})},
        )

    first = read()
    assert first.status_code == 200 and "body" not in first.json()["tasks"][0], "brief rows carry no body"
    tag = first.headers["etag"]
    post(api, "tasks/" + other["id"], {"version": other["version"], "title": "Plan the offsite in May"})
    assert read(tag).status_code == 304, "a change outside the rows sends no body"
    post(api, "tasks/" + mine["id"], {"version": mine["version"], "title": "Check the backups twice"})
    changed = read(tag)
    assert changed.status_code == 200 and "Check the backups twice" in changed.text


def test_a_batch_read_returns_only_readable_tasks_and_names_the_rest_missing(api):
    seen = post(api, "tasks", {"owner": "assistant", "title": "Plan the offsite", "body": "Soon."})
    hidden = post(api, "tasks", {"owner": "ops", "title": "Check the backups", "body": "Please."})
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", people=["ana"])
    got = tasks(api, f"ids={seen['id']},{hidden['id']},nope&brief=true", token="cara-test")
    assert [t["id"] for t in got["tasks"]] == [seen["id"]] and "body" not in got["tasks"][0]
    assert got["missing"] == [hidden["id"], "nope"], "a task the reader cannot see is missing, as unknown ids are"
    both = tasks(api, f"ids={seen['id']},{hidden['id']}")
    assert {t["id"] for t in both["tasks"]} == {seen["id"], hidden["id"]} and both["missing"] == []


def test_task_list_keeps_one_snapshot_and_next_read_sees_revocation(api, monkeypatch):
    store = api.app.state.store
    with store.transaction() as c:
        private = H.task_create(
            c, "human:cara", "Private agenda", "Sensitive details", "human:ben", private=True, lint=False
        )
    original = H.resolve_actor
    changed = False

    def revoke_after_owner_read(c, actor):
        nonlocal changed
        resolved = original(c, actor)
        if actor == "ben" and not changed:
            changed = True
            with store.transaction() as write:
                H.task_reassign(write, H.TICO_ACTOR, private["id"], "human:ana", "Ana takes it")
        return resolved

    monkeypatch.setattr(H, "resolve_actor", revoke_after_owner_read)
    first = tasks(api, ACTIVE + "&owner=ben", token="ben-test")
    assert changed
    rows = [t for t in first["tasks"] if t["id"] == private["id"]]
    assert len(rows) == 1 and rows[0]["owner_id"] == "human:ben"
    assert private["id"] not in str(tasks(api, ACTIVE, token="ben-test"))
    assert private["id"] in {t["id"] for t in tasks(api, ACTIVE, token="ana-test")["tasks"]}


def test_hot_read_helpers_do_not_write_to_their_snapshot(api, monkeypatch):
    from contextlib import contextmanager
    from backend.tests.helpers.api import assign, runner

    store = api.app.state.store
    with store.transaction() as c:
        H.task_create(c, "human:cara", "Private agenda", "Sensitive details", "human:ben", private=True, lint=False)
        H.status_set(c, "bot:ops", "ops", "idle", "Ready")
    computer = runner(api)
    assign(api, computer, "ops")
    original = store.read_transaction
    loans = []
    reads = []

    @contextmanager
    def read_only():
        with original() as c:
            loans.append(c)
            before = c.total_changes
            yield c
            # A pooled connection can already have changes from an earlier writer.
            assert c.total_changes == before, "a hot read helper wrote to its snapshot"
            reads.append(c.total_changes - before)

    monkeypatch.setattr(store, "read_transaction", read_only)
    for token in ("ana-test", "ben-test", "cara-test"):
        for path in ("tasks?owner=ops", "status", "status?bot=ops", "config"):
            get(api, path, token=token)
    get(api, "runners/assignments", token=computer["token"])
    first = api.get("/api/v2/tasks", headers=headers())
    unchanged = api.get("/api/v2/tasks", headers={**headers(), "If-None-Match": first.headers["etag"]})
    assert unchanged.status_code == 304
    get(api, "tasks?limit=0", expected=422)
    assert len(loans) == 16
    assert reads == [0] * 15, "the rejected request exits through the exception path"
    assert all(not c.in_transaction for c in loans)
    assert all(not c.in_transaction for c in store.pool)


def test_a_task_list_leaves_its_connection_to_the_pool(api, monkeypatch):
    # A changed connection (a SQL function, an authorizer) is closed after its read: a list that did that
    # made every list open a new connection and parse the whole schema again.
    post(api, "tasks", {"owner": "ben", "title": "Draft the agenda", "body": "Please."})
    store = api.app.state.store
    get(api, "tasks")
    opened = []
    connect = store.connect
    monkeypatch.setattr(store, "connect", lambda *a, **k: opened.append(1) or connect(*a, **k))
    for token in ("ana-test", "ben-test"):
        get(api, "tasks", token=token)
    assert opened == []


def test_a_deleted_task_with_no_trash_row_is_reported_gone_to_its_reader(api):
    # Its trash snapshot purged, the change row's own snapshot says who could read it: its reader is told it is gone.
    made = post(api, "tasks", {"owner": "ben", "title": "Order lunch", "body": "Please."})
    cursor = tasks(api, ACTIVE)["cursor"]
    post(api, "tasks/" + made["id"] + "/delete", {})
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM task_trash WHERE task_id=?", (made["id"],))
    assert made["id"] in delta(api, ACTIVE, cursor)["gone"]


def test_delta_reports_gone_after_page_link_and_privacy_change(api):
    # Linking a page logs topic='tasks', kind='files', ref='<page_id>' before the update/delete snapshot row.
    # Task delta reads must ignore non-snapshot refs so the real _WAS snapshot still puts the task in `gone`.
    made = post(api, "tasks", {"owner": "ana", "title": "Shared before link", "body": "Please."})
    assert made["id"] in {t["id"] for t in tasks(api, ACTIVE, token="cara-test")["tasks"]}
    cursor = tasks(api, ACTIVE, token="cara-test")["cursor"]
    page = post(api, "pages", {"name": "notes.html", "text": "<p>Hello</p>"})["page"]
    post(api, f"pages/{page['file_id']}/links", {"target": "task:" + made["id"], "role": "related"})
    post(api, f"tasks/{made['id']}", {"private": True})
    diff = delta(api, ACTIVE, cursor, token="cara-test")
    assert made["id"] in diff["gone"]
    assert made["id"] not in {t["id"] for t in diff["tasks"]}


def test_an_unknown_filter_is_refused_not_ignored(api):
    """A filter the list does not take answers 422 naming it, never the list without it (#150: `assignee=` read as
    no filter and answered every open task). An assignee that names nobody is refused the same way."""
    post(api, "tasks", {"owner": "ben", "title": "Draft the agenda", "body": "Please."})
    r = api.get("/api/v2/tasks?developer=bot:x&status=open", headers=headers())
    assert r.status_code == 422, r.text
    error = r.json()["error"]
    assert error["code"] == "filter" and "developer" in error["detail"]
    assert "assignee" in error["detail"] and "waiting_on" in error["detail"]  # the filters it does take
    for nobody in ("bot:x", ""):
        r = api.get(f"/api/v2/tasks?assignee={nobody}&status=open", headers=headers())
        assert r.status_code == 422 and r.json()["error"]["code"] == "assignee", (nobody, r.text)
    # A hidden/Private bot the caller may not see is refused as someone who is not there: never leaks existence.
    from backend.tests.helpers.teammate_access import set_access

    only_ana = {"people": ["ana"]}
    set_access(api, "bots/finance", see=only_ana, read=only_ana, write=only_ana)
    unseen = api.get("/api/v2/tasks?assignee=bot:finance&status=open", headers=headers("cara-test"))
    nobody = api.get("/api/v2/tasks?assignee=bot:nobody&status=open", headers=headers("cara-test"))
    assert unseen.status_code == 422 and unseen.json()["error"] == nobody.json()["error"], unseen.text
    assert api.get("/api/v2/tasks?assignee=bot:finance&status=open", headers=headers()).status_code == 200
    # A delta read is refused the same way.
    cursor = tasks(api, ACTIVE)["cursor"]
    r = api.get(f"/api/v2/tasks?status=open&changed_after={cursor}&colour=red", headers=headers())
    assert r.status_code == 422 and r.json()["error"]["code"] == "filter" and "colour" in r.text, r.text
    assert api.get("/api/v2/tasks?owner=bot:x", headers=headers()).status_code == 200
    assert get(api, "tasks?owner=bot:ops&status=open")["tasks"] == []  # owner= still filters


def test_exact_refuses_a_requester_that_names_nobody_and_the_tracker_reads_only_its_person(api):
    """Tico's tracker reads the open tasks one person asked for: requester=<their actor id>&exact=true. A requester the
    roster does not know (the literal `me`) answers 422, never the list without that filter (#4779)."""
    mine = post(api, "tasks", {"owner": "ben", "title": "Draft the agenda", "body": "Please."})
    finished = post(api, "tasks", {"owner": "ben", "title": "Book the room", "body": "Please."})
    post(api, f"tasks/{finished['id']}/move", {"to": "closed"})
    theirs = post(api, "tasks", {"owner": "ana", "title": "Order lunch", "body": "Please."}, token="ben-test")
    r = api.get("/api/v2/tasks?requester=me&status=open&exact=true", headers=headers())
    assert r.status_code == 422 and r.json()["error"]["code"] == "requester", r.text
    r = api.get("/api/v2/tasks?owner=nobody-here&exact=true", headers=headers())
    assert r.status_code == 422 and r.json()["error"]["code"] == "owner", r.text
    # An empty name is no name either: refused, not dropped.
    for empty, code in (("requester=", "requester"), ("owner=", "owner")):
        r = api.get(f"/api/v2/tasks?{empty}&status=open&exact=true", headers=headers())
        assert r.status_code == 422 and r.json()["error"]["code"] == code, (empty, r.text)
    # Without exact the unknown name still drops the filter: the reason the tracker always sends it.
    assert theirs["id"] in {t["id"] for t in tasks(api, "requester=me&status=open")["tasks"]}
    tracked = tasks(api, "requester=human:ana&status=open&snoozed=all&exact=true")["tasks"]
    assert [t["id"] for t in tracked] == [mine["id"]]


def test_every_filter_the_list_takes_still_answers(api):
    from backend import task_list_routes

    from backend.entities import store as ES

    made = post(api, "tasks", {"owner": "ben", "title": "Draft the agenda", "body": "Please."})
    with api.app.state.store.transaction() as c:  # the entity filter names one the reader sees
        ES.upsert(c, "human:ana", "organization", match={"domain": "acme.example"}, name="Acme")
    cursor = tasks(api, ACTIVE)["cursor"]
    values = {
        "owner": "ben",
        "requester": "ana",
        "assignee": "me",
        "status": "open",
        "lane": "company",
        "label": "area-a",
        "limit": "10",
        "per_stage_limit": f"10&pipeline={made.get('pipeline_id') or 'engineering'}",
        "offset": "0",
        "sort": "queue",
        "number": "1",
        "updated_since": "2026-01-01T00:00:00Z",
        "brief": "true",
        "member": "ana",
        "role": "requester&member=ana",  # role narrows member
        "changed_after": cursor,
        "ids": made["id"],
        "snoozed": "all",
        "q": "agenda",
        "pipeline": made.get("pipeline_id") or "engineering",
        "stage": made.get("stage_id") or "engineering-build",
        "waiting_on": "ben",
        "pushed_past": "false",
        "search": "agenda",
        "owners": "human:ben",
        "stages": made.get("stage_id") or "general-todo",
        "requesters": "human:ana",
        "labels": "area-a",
        "turn": "human:ben",
        "due": "any",
        "after": base64.urlsafe_b64encode(json.dumps([0, 1, "", ""]).encode()).decode().rstrip("="),  # a queue key
        "counts": "stage",
        "exact": "true",
        "link": "github:pr:acme/app%231",
        "link_url": "https%3A%2F%2Facme.example%2Fcards%2F1",
        "entity": "acme.example",
        "claimable": "true",
        "rank": "search&search=agenda",
        "thread": "main",
        "on_behalf_of": "default",
    }
    assert set(values) == task_list_routes.LIST_FILTERS | {"on_behalf_of"}
    for name, value in values.items():
        r = api.get(f"/api/v2/tasks?{name}={value}", headers=headers())
        assert r.status_code == 200, (name, r.text)


def test_the_filter_list_is_what_the_route_declares(api):
    """LIST_FILTERS is kept by hand next to the handler; it must name exactly the route's query parameters."""
    from backend import task_list_routes

    route = next(r for r in api.app.routes if getattr(r, "path", "") == "/api/v2/tasks" and "GET" in r.methods)
    assert {p.alias for p in route.dependant.query_params} == task_list_routes.LIST_FILTERS


def test_claimable_pages_include_team_and_unstaffed_support_only(api):
    post(api, "groups", {"name": "Sales", "add": {"people": ["ben", "cara"]}})
    support = post(api, "pipelines/service-desk", {"name": "Service desk", "stages": [{"name": "Inbox"}]})["pipeline"]

    def made(title, owner="ana", **kw):
        made = post(
            api,
            "tasks",
            {"title": title, "body": "Please review.", "owner": owner, "private": False, **kw},
        )
        assert "id" in made, made
        return made["id"]

    team = made("Send the draft", "ben")
    made("Send the receipt")
    unassigned = made("Review the ticket", pipeline=support["id"])
    claimed = made("Reply to the customer", pipeline=support["id"])
    private = made("Check a private ticket", pipeline=support["id"], private=True)
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", people=["ana"])
        c.execute("UPDATE pipelines SET preset='support' WHERE id=?", (support["id"],))
        c.execute("UPDATE tasks SET assignee_id=NULL WHERE id IN (?,?)", (unassigned, private))
        c.execute("UPDATE task_move_guards SET open=1, task_id=? WHERE id=1", (unassigned,))
        c.execute("UPDATE tasks SET owner_id=NULL WHERE id=?", (unassigned,))
        c.execute("UPDATE task_move_guards SET open=0, task_id=NULL WHERE id=1")
        c.execute("UPDATE tasks SET assignee_id='human:ana' WHERE id=?", (claimed,))
        who = api.app.state.store.settings.test_identities["cara-test"]
        assert api.app.state.auth.unreadable_bots(c, who)

    query = "/api/v2/tasks?claimable=true&status=open&limit=1&counts=stage"
    first = api.get(query, headers=headers("cara-test"))
    assert first.status_code == 200, first.text
    page = first.json()
    assert page["counts"]["total"] == 2
    assert page["tasks"][0]["entity_id"] == ""
    second = api.get(f"{query}&after={page['next_after']}", headers=headers("cara-test")).json()
    assert {page["tasks"][0]["id"], second["tasks"][0]["id"]} == {team, unassigned}

    store, auth = api.app.state.store, api.app.state.auth
    reader = store.settings.test_identities["cara-test"]

    def set_availability(value):
        with store.read() as c:
            before = E.latest(c)
        response = api.put("/api/v2/humans/ana/availability", json={"availability": value}, headers=headers())
        assert response.status_code == 200, response.text
        with store.read() as c:
            [(seq, topic, event)] = E.read(c, auth, reader, before, topics=("setup",))[0]
        assert seq > before and topic == "setup" and event["area"] == "availability"
        assert event["actor"] is None and set(event) == {"seq", "actor", "at", "area"}

    set_availability("off")
    full = "claimable=true&status=open"
    now = tasks(api, full, "cara-test")
    assert {t["id"] for t in now["tasks"]} == {team, claimed, unassigned}
    assert (
        get(api, f"tasks?{full}&changed_after={now['cursor']}", "cara-test", expected=422)["error"]["code"]
        == "claimable"
    )

    set_availability(None)
    assert {t["id"] for t in tasks(api, full, "cara-test")["tasks"]} == {team, unassigned}
    with store.transaction() as c:
        c.execute("UPDATE humans SET availability='off', availability_until='2000-01-01T00:00:00Z' WHERE id='ana'")
    assert {t["id"] for t in tasks(api, full, "cara-test")["tasks"]} == {team, unassigned}


def test_task_lists_briefs_and_events_keep_relationship_ids_without_names(api):
    from backend import task_list_routes
    from backend.entities import store as entities

    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        entity = entities.upsert(c, "human:ana", "organization", match={"name": "Acme Shop"})["id"]
        entities.add_source(c, "human:ana", entity, "note_me", "human:ana", visibility="restricted")
    post(api, "groups", {"name": "Sales", "add": {"people": ["ben", "cara"]}})
    made = post(api, "tasks", {"title": "Confirm the order", "body": "Please.", "owner": "ben", "entity": entity})
    task_id = made.get("task", made)["id"]
    post(api, f"tasks/{task_id}/asks", {"to": "ben", "line": "OK the order?", "kind": "ok"})

    _, _, task_views, _ = task_list_routes.readers(auth)
    with store.transaction() as c:
        cursor = E.latest(c)
        c.execute("UPDATE tasks SET title='Confirm the revised order' WHERE id=?", (task_id,))
    who = store.settings.test_identities["ben-test"]
    with store.read() as c:
        [(_, _, event)] = E.read(c, auth, who, cursor, topics=("tasks",), task_views=task_views)[0]

    rows = [
        *tasks(api, f"ids={task_id}&brief=true", "ben-test")["tasks"],
        *tasks(api, f"ids={task_id}&claimable=true", "ben-test")["tasks"],
        get(api, f"tasks/{task_id}", "ben-test")["task"],
        get(api, "needs-you?limit=1", "ben-test")["items"][0]["task"],
        event["task"],
    ]
    assert len(rows) == 5
    assert all(row["entity_id"] == entity and "entity_name" not in row for row in rows)


def test_contacts_names_reads_current_visibility_and_caps_the_batch(api):
    from backend.entities import store as entities
    from backend.tests.helpers.mcp import call

    store = api.app.state.store
    with store.transaction() as c:
        visible, private, merged, deleted = (
            entities.upsert(c, "human:ana", "organization", match={"name": label})["id"]
            for label in ("Acme Shop", "Acme Services", "Acme Supply", "Acme Partners")
        )
        entities.add_source(c, "human:ana", private, "note_me", "human:ana", visibility="restricted")
        entities.add_source(c, "human:ana", private, "note_me", "human:ben", visibility="restricted")
        c.execute("UPDATE entities SET status='merged', merged_into_id=? WHERE id=?", (visible, merged))
        c.execute("UPDATE entities SET deleted_at=? WHERE id=?", (H.now(), deleted))

    def lookup(ids):
        return api.post("/api/v2/entities/names", json={"ids": ids}, headers={"Authorization": "Bearer ben-test"})

    ids = [visible, private, merged, deleted, "missing", visible]
    response = lookup(ids)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    assert response.json() == {"names": {visible: "Acme Shop", private: "Acme Services"}}
    with store.transaction() as c:
        c.execute(
            "DELETE FROM entity_sources WHERE entity_id=? AND source_type='note_me' AND source_id='human:ben'",
            (private,),
        )
    assert lookup(ids).json() == {"names": {visible: "Acme Shop"}}
    assert call(api, "tico_contacts_names", {"ids": ids}, token="ben-test") == (
        False,
        {"names": {visible: "Acme Shop"}},
    )
    page = [visible, *(f"missing-{i}" for i in range(99))]
    assert lookup(page).json() == {"names": {visible: "Acme Shop"}}
    assert lookup([*page, private]).status_code == 422


def test_contacts_names_rechecks_an_expiring_finance_grant(api, time_machine):
    from backend.modules.finance.finance import actions as finance
    from backend.modules.finance.finance.store import contacts, ledger
    from backend.tests.helpers.finance_fixtures import AT, OWNER, act, spend

    time_machine.move_to(AT, tick=False)
    until = "2026-10-15T13:00:00.000000Z"
    with api.app.state.store.transaction() as c:
        finance.setup(c, OWNER, AT)
        vendor = contacts.create(c, ledger.book(c).id, {"name": "Acme Vendor", "kind": "vendor"}, AT, OWNER)
        spend(c, "6100", 500, vendor=vendor)
        assert (
            act(c, OWNER, "view_grant", {"subject": "human:cara", "what": "expenses", "expires_at": until}).status
            == "committed"
        )

    def names():
        return post(api, "entities/names", {"ids": [vendor]}, token="cara-test")["names"]

    assert names() == {vendor: "Acme Vendor"}
    time_machine.move_to(until, tick=False)
    assert names() == {}


def test_a_task_asking_the_reader_names_its_visit_so_needs_you_reads_that_one_ask_by_id(api):
    """The app opens a task's ask without paging through Needs you: the task's read and its list row carry the open
    visit (a row only while its turn is an ask), and `needs-you?ids=<visit>:<requirement>` sends that ask alone."""
    from backend import task_engine as TE

    plain = post(api, "tasks", {"owner": "ben", "title": "Draft the agenda", "body": "Please."})
    row = post(api, "tasks", {"owner": "bot:ops", "title": "Review the plan", "body": "Please review."})
    with api.app.state.store.transaction() as c:
        version = H.task(c, row["id"])["version"]
        TE.add_requirement(c, row["id"], "human:ana", "ok", "human:ana", "Ready?", seen_version=version)
        (visit,) = c.execute("SELECT id FROM visits WHERE task_id=? AND left_at IS NULL", (row["id"],)).fetchone()
    task = get(api, f"tasks/{row['id']}")["task"]
    assert task["visit_id"] == visit
    [rid] = [w["requirement_id"] for w in task["waits"] if w["ask"] and w["who"] == "human:ana"]
    rows = {r["id"]: r for r in tasks(api, f"{ACTIVE}&brief=1")["tasks"]}
    assert rows[row["id"]]["turn"]["ask"] and rows[row["id"]]["visit_id"] == visit
    assert "visit_id" not in rows[plain["id"]], "a row whose turn is no ask carries none"
    one = get(api, f"needs-you?ids={visit}:{rid}")
    assert [x["id"] for x in one["items"]] == [f"{visit}:{rid}"] and one["items"][0]["task_id"] == row["id"]


def stage_board(api):
    """A pipeline of three stages holding tasks of two owners, a label, a search word, a snoozed one and a done one."""
    pipeline = post(
        api,
        "pipelines/launch",
        {"name": "Launch", "stages": [{"name": "Plan"}, {"name": "Build"}, {"name": "Check"}]},
    )["pipeline"]
    plan, build, check = (s["id"] for s in pipeline["stages"])
    made = {}
    for title, owner, labels, stage in (
        ("Draft the launch agenda", "ben", ["area-a"], plan),
        ("Book the launch room", "ben", [], plan),
        ("Order the launch badges", "cara", ["area-a"], build),
        ("Print the launch agenda", "cara", [], build),
        ("Check the launch slides", "ben", [], check),
        ("Check the launch venue", "cara", [], check),
    ):
        row = post(api, "tasks", {"owner": owner, "title": title, "pipeline": pipeline["id"], "labels": labels})
        if stage != plan:
            post(api, f"tasks/{row['id']}/move", {"to": stage})
        if row["owner_id"] != "human:" + owner:  # a new pipeline's stage picks its own owner first
            post(api, f"tasks/{row['id']}/owner", {"owner": owner, "why": "Theirs"})
        made[title] = row["id"]
    post(api, f"tasks/{made['Book the launch room']}/snooze", {"until": "2099-01-05", "why": "Later"})
    post(api, f"tasks/{made['Check the launch venue']}/done", {"note": "Booked."})
    return pipeline["id"], made


def test_stage_counts_are_what_the_list_selects_under_each_filter_on_any_page(api):
    from collections import Counter

    pipeline, _ = stage_board(api)
    for query in (
        f"pipeline={pipeline}",
        f"pipeline={pipeline}&status=open",
        f"pipeline={pipeline}&status=all",
        f"pipeline={pipeline}&snoozed=only",
        f"pipeline={pipeline}&owner=cara",
        f"pipeline={pipeline}&label=area-a",
        f"pipeline={pipeline}&search=agenda",
        f"pipeline={pipeline}&q=launch badges",
        f"pipeline={pipeline}&owners=human:ben&status=all",
        "status=open",
    ):
        whole = tasks(api, query + "&limit=500")["tasks"]
        want = Counter(t["stage_id"] for t in whole)
        # The first page of one row and the second page count the same: the counts are of every page.
        first = tasks(api, query + "&limit=1&counts=stage")
        assert first["counts"] == {"total": len(whole), "stage": {k: n for k, n in sorted(want.items()) if k}}, query
        if first["next_after"]:
            second = tasks(api, f"{query}&limit=1&counts=stage&after={first['next_after']}")
            assert second["counts"] == first["counts"], query
    assert "counts" not in tasks(api, f"pipeline={pipeline}")


def test_stage_counts_leave_out_the_tasks_a_reader_may_not_read(api):
    shared = post(api, "tasks", {"owner": "ben", "title": "Review the launch copy", "body": "Please."})
    secret = post(
        api, "tasks", {"owner": "ben", "title": "Review the launch salaries", "body": "Please.", "private": True}
    )
    assert shared["stage_id"] == secret["stage_id"]
    stage = secret["stage_id"]
    query = f"{ACTIVE}&search=launch&counts=stage"
    ana, cara = tasks(api, query), tasks(api, query, token="cara-test")
    assert {t["id"] for t in ana["tasks"]} == {shared["id"], secret["id"]}
    assert [t["id"] for t in cara["tasks"]] == [shared["id"]]
    assert ana["counts"] == {"total": 2, "stage": {stage: 2}}
    assert cara["counts"] == {"total": 1, "stage": {stage: 1}}
    # A filter that names only the hidden task counts nothing for her.
    assert tasks(api, query + "&q=salaries", token="cara-test")["counts"] == {"total": 0, "stage": {}}
    assert tasks(api, query + "&q=salaries")["counts"] == {"total": 1, "stage": {stage: 1}}


def test_counts_refuse_another_kind_or_a_delta_and_change_the_etag_beyond_the_page(api):
    pipeline, made = stage_board(api)
    for bad in ("counts=owner", f"counts=stage&changed_after={tasks(api, ACTIVE)['cursor']}"):
        r = api.get(f"/api/v2/tasks?{bad}", headers=headers())
        assert r.status_code == 422 and r.json()["error"]["code"] == "counts", r.text
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET rank=-1 WHERE id=?", (made["Draft the launch agenda"],))  # first on every page 1
    plain = f"/api/v2/tasks?pipeline={pipeline}&limit=1"
    counted = plain + "&counts=stage"
    first, tags = (
        api.get(counted, headers=headers()),
        {p: api.get(p, headers=headers()).headers["etag"] for p in (plain, counted)},
    )
    assert api.get(counted, headers={**headers(), "If-None-Match": tags[counted]}).status_code == 304
    # A new task lands past the first page: the page's rows are the same (a plain read is still a 304), but the
    # counts are not, so a read with counts answers in full.
    post(api, "tasks", {"owner": "ben", "title": "Check the launch lights", "pipeline": pipeline})
    assert api.get(plain, headers={**headers(), "If-None-Match": tags[plain]}).status_code == 304
    again = api.get(counted, headers={**headers(), "If-None-Match": tags[counted]})
    assert again.status_code == 200 and again.json()["tasks"] == first.json()["tasks"]
    assert again.json()["counts"]["total"] == first.json()["counts"]["total"] + 1


def test_a_task_read_carries_its_chat_and_links_and_so_does_its_row(api):
    row = post(api, "tasks", {"owner": "ben", "title": "Draft the launch agenda", "body": "Please."})
    post(api, f"tasks/{row['id']}/links", {"url": "https://docs.acme.example/agenda", "title": "Agenda"})
    with api.app.state.store.read() as c:
        chat = H.task(c, row["id"])["conversation_id"]
    task = get(api, f"tasks/{row['id']}")["task"]
    assert chat and task["conversation_id"] == chat
    assert [(link["url"], link["title"], link["kind"]) for link in task["links"]] == [
        ("https://docs.acme.example/agenda", "Agenda", "url")
    ]
    [listed] = [t for t in tasks(api, ACTIVE + "&brief=1")["tasks"] if t["id"] == row["id"]]
    assert listed["conversation_id"] == chat and [link["id"] for link in listed["links"]] == [task["links"][0]["id"]]


def test_a_persons_private_ticket_stays_theirs_past_in_progress_and_leaves_when_reassigned(api):
    """BotDesk's "my tickets": a stage move changes who has a ticket, never who it is for. A person's private ticket in
    an agent's QA stage is missing from owner=<them> and found by assignee=me, and they can open it. Reassigning it away
    tells their delta read it is gone."""
    from backend.tests.helpers import engine as X

    store = api.app.state.store
    done = [{"kind": "owner_done"}]
    with store.transaction() as c:
        qa, builder = X.bot(c, "qa"), X.bot(c, "builder")
        stages = ({"name": "In progress", "owner": "assignee", "requirements": done},)
        X.pipeline(c, "dev", "Dev", (*stages, {"name": "QA", "owner": qa, "requirements": done}))
        made = H.task_create(
            c, "human:cara", "Fix the login page", "What to do.", "human:ben", pipeline="dev", private=True, lint=False
        )
    tid = made["id"]
    path = "tasks/" + tid
    post(api, path + "/readers", {"add": ["bot:qa"]}, "cara-test")  # so QA still reads it once it leaves QA
    post(api, path + "/done", {"note": "Fixed.", "version": get(api, path, "ben-test")["task"]["version"]}, "ben-test")
    row = get(api, path, "ben-test")["task"]  # 404 before: a private ticket only its parties and readers open
    assert (row["owner_id"], row["assignee_id"]) == (qa, "human:ben")
    assert tid not in {t["id"] for t in tasks(api, "owner=human:ben&status=open", "ben-test")["tasks"]}
    mine = tasks(api, "assignee=me&status=open&counts=stage", "ben-test")
    assert [t["id"] for t in mine["tasks"]] == [tid] and mine["counts"]["total"] == 1
    assert [t["id"] for t in tasks(api, "assignee=human:ben&status=open", "cara-test")["tasks"]] == [tid]

    cursor = mine["cursor"]
    version = get(api, path, "cara-test")["task"]["version"]
    post(api, path + "/move", {"to": "In progress", "why": "Back for the edge case.", "version": version}, "cara-test")
    version = get(api, path, "cara-test")["task"]["version"]
    post(api, path + "/owner", {"owner": "builder", "why": "Builder takes it.", "version": version}, "cara-test")
    assert get(api, path, "cara-test")["task"]["assignee_id"] == builder

    get(api, path, "ben-test", expected=404)
    changed = delta(api, "assignee=me&status=open", cursor, "ben-test")
    assert changed["tasks"] == [] and changed["gone"] == [tid]


def test_a_person_assignee_opens_a_company_ticket_held_by_an_agent_they_cannot_read_by_any_name(api):
    """A person assignee reads a ticket as its requester does: a company ticket held by an agent whose activity they
    may not read opens for both, by its id, its #number and in a list, while for anyone else it stays shut."""
    from backend.tests.helpers.api import as_member

    with api.app.state.store.transaction() as c:
        made = H.task_create(c, "human:cara", "Fix the login page", "What.", "bot:ops", private=False, lint=False)
        other = H.task_create(c, "human:cara", "Fix the signup page", "What.", "bot:ops", private=False, lint=False)
        c.execute("UPDATE tasks SET assignee_id='human:ben' WHERE id=?", (made["id"],))
        restrict(c, "ops", people=["ana"])
    as_member(api, "ben@acme.example")
    for token in ("ben-test", "cara-test"):
        for path in (made["id"], f"%23{made['number']}"):
            assert api.get(f"/api/v2/tasks/{path}", headers=headers(token)).status_code == 200, (token, path)
        assert made["id"] in {t["id"] for t in tasks(api, "status=open", token)["tasks"]}, token
    assert api.get(f"/api/v2/tasks/%23{other['number']}", headers=headers("ben-test")).status_code in (403, 404)
    assert other["id"] not in {t["id"] for t in tasks(api, "status=open", "ben-test")["tasks"]}


def test_an_agent_assignee_is_not_told_a_hidden_teammate_a_person_assignee_would_be(api):
    """Wave 1a-3: active humans stay visible (`Known.people == set()`), while for any unseen actor in `Known._people`
    a person assignee is a party who sees them and an agent assignee is not."""
    from backend import teammate_access as TA
    from backend.tests.helpers.teammate_access import set_access

    only_ana = {"people": ["ana"]}
    set_access(api, "humans/ben", see=only_ana, read=only_ana, write=only_ana)
    set_access(api, "bots/finance", see=only_ana, read=only_ana, write=only_ana)
    auth = api.app.state.auth
    row = {"id": "t1", "owner_id": "human:ana", "requester_id": "human:ben", "readers": []}
    with api.app.state.store.read() as c:
        agent = TA.Known(c, Identity("bot:ops", "bot"), auth)
        person = TA.Known(c, api.app.state.store.settings.test_identities["cara-test"], auth)
        # Active coworkers are never hidden; Private bots are in `strangers`.
        assert agent.people == set() and "bot:finance" in agent.strangers
        assert person.people == set() and "bot:finance" in person.strangers
        # Party-vs-agent-assignee redaction invariant still holds whenever `Known._people` marks an unseen actor.
        agent._people = {"human:ben"}
        person._people = {"human:ben"}
        assert agent.task({**row, "assignee_id": "bot:ops"})["requester_id"] == ""
        assert person.task({**row, "assignee_id": "human:cara"})["requester_id"] == "human:ben"


def test_per_stage_limit_caps_each_stage_independently_so_busy_stages_never_hide_quieter_ones(api):
    """A board read with `per_stage_limit` returns up to N tasks per stage in the chosen sort plus exact stage counts,
    rather than letting one large stage exhaust a global limit and hide later stages."""
    pipeline, _ = stage_board(api)
    with api.app.state.store.read() as c:
        stages = [
            r[0]
            for r in c.execute(
                "SELECT id FROM stages WHERE pipeline_id=? AND kind='work' ORDER BY position", (pipeline,)
            ).fetchall()
        ]
    plan, build, check = stages
    for i in range(4):
        post(api, "tasks", {"owner": "ben", "title": f"Extra plan task {i}", "pipeline": pipeline})
    # Plan has 5 open tasks (1 unsnoozed from stage_board + 4 new), Build has 2, Check has 1 open.
    res = tasks(api, f"pipeline={pipeline}&status=open&per_stage_limit=2&counts=stage")
    by_stage: dict[str, list[dict]] = {}
    for row in res["tasks"]:
        by_stage.setdefault(row["stage_id"], []).append(row)
    assert len(by_stage[plan]) == 2
    assert len(by_stage[build]) == 2
    assert len(by_stage[check]) == 1
    assert res["counts"] == {"total": 8, "stage": {build: 2, check: 1, plan: 5}}
    assert res["next_after"] is None and res["next_offset"] is None

    # Refuses out-of-range limits and combinations with global paging or delta reads.
    cursor = res["cursor"]
    for bad in (
        "per_stage_limit=10",
        f"pipeline={pipeline}&per_stage_limit=0",
        f"pipeline={pipeline}&per_stage_limit=201",
        f"pipeline={pipeline}&per_stage_limit=10&offset=1",
        f"pipeline={pipeline}&per_stage_limit=10&changed_after={cursor}",
        f"pipeline={pipeline}&stage={plan}&sort=priority&per_stage_limit=10",
    ):
        r = api.get(f"/api/v2/tasks?{bad}", headers=headers())
        assert r.status_code == 422 and r.json()["error"]["code"] == "per_stage_limit", (bad, r.text)


def seed_list(api, n, start):
    with api.app.state.store.transaction() as c:
        for k in range(start, start + n):
            H.task_create(
                c,
                "human:ana",
                f"List task {k}",
                "The body of a task. " * 150,
                "bot:ops" if k % 2 else "bot:assistant",
                labels=["area-a"] if k % 3 == 0 else None,
            )


def counted_page(api, monkeypatch):
    """The page's statements, with the roster cache empty so that every read of it is counted."""
    api.app.state.store.roster_rows.clear()
    body, count = status_page(api, monkeypatch, "/api/v2/tasks?limit=500")
    return body, count


def test_a_task_page_is_the_same_rows_in_the_same_order_and_costs_the_same_statements_at_any_size(api, monkeypatch):
    """The task list reads its page's ids from an index, then each row once: the same rows in the same order as the
    whole read, and the same statements however many tasks the company has."""
    seed_list(api, 10, 0)
    counted_page(api, monkeypatch)  # the first read of a company writes its roster rows
    _, small = counted_page(api, monkeypatch)
    seed_list(api, 90, 10)
    body, big = counted_page(api, monkeypatch)
    assert big == small
    store = api.app.state.store
    with store.read_transaction() as c:
        whole = [row["id"] for row in H.tasks(c, limit=None)]  # the unpaged read, which sorts whole rows
    assert len(whole) == 100 and [row["id"] for row in body["tasks"]] == whole[:500]


def test_a_list_row_carries_a_tag_cut_down_but_hides_one_naming_a_page_the_reader_cannot_open(api):
    """A list row's tag is its id, key, label, kind, owner and metadata. A tag whose notes name a page the reader may
    not open (its notes are the deleted page's link) is hidden whole, on the list as on the task's own read: it is
    checked before it is cut down."""
    gone = "file-" + "d" * 24
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Tagged task", None, "bot:ops")
        now = H.now()
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,state,first_activity_at,"
            "last_activity_at) VALUES(?,'ops','bot','gone','Gone','page','text/html','tico_blob','deleted',?,?)",
            (gone, now, now),
        )
        c.execute("INSERT INTO pages(file_id,deleted_at,created_at,updated_at) VALUES(?,?,?,?)", (gone, now, now, now))
        for tag, markdown in (("tag-plain", "Ship it"), ("tag-gone", f"/api/v2/files/{gone}")):
            c.execute(
                "INSERT INTO tags(id,key,label,metadata,markdown,owner,created_at,updated_at) "
                "VALUES(?,?,?,'{\"area\":\"web\"}',?,'human:ben',?,?)",
                (tag, tag, tag.title(), markdown, now, now),
            )
            c.execute("INSERT INTO task_tags(task_id,tag_id) VALUES(?,?)", (task["id"], tag))
    listed = api.get("/api/v2/tasks?ids=" + task["id"], headers=headers()).json()["tasks"][0]["tags"]
    whole = api.get("/api/v2/tasks/" + task["id"], headers=headers()).json()["task"]["tags"]
    assert listed[0] == {
        "id": "tag-plain",
        "key": "tag-plain",
        "label": "Tag-Plain",
        "kind": "",
        "owner": "human:ben",
        "owner_name": "Ben",
        "metadata": {"area": "web"},
    }
    assert whole[0]["markdown"] == "Ship it" and whole[0]["created_at"]  # the task's own read keeps the whole tag
    assert listed[1] == whole[1] == {"removed": True, "label": "A deleted page"}


def test_task_list_page_reads_its_tasks_once_and_answers_the_same(api, monkeypatch):
    """A task list page reads its rows once: the turn and late columns take them from the page's own read."""
    # TIDY, Nov 19: GET /api/v2/tasks read its 500 rows, then waiting_on.prime read the same 500 rows again for each
    # row's turn (SELECT * FROM tasks WHERE id IN json_each), 0.7-1.3 s of a busy server. The page's read now serves
    # the engine's one-task reads of them.
    store = api.app.state.store
    with store.transaction() as c:
        X.bot(c, "builder", computer=False)
        X.pipeline(c)
        for k in range(12):
            X.new_task(c, X.ANA, f"Open task {k}", assignee="bot:builder" if k % 2 else X.ANA)
    for path in ("/api/v2/tasks?status=open", "/api/v2/tasks?status=open&sort=finished"):
        status_page(api, monkeypatch, path)  # warm: the table checks each connection keeps
        kept, statements = status_page(api, monkeypatch, path)
        reread = [sql for sql in statements_of(api, monkeypatch, path) if rereads_tasks(sql)]
        assert len(kept["tasks"]) == 12 and reread == [], (path, reread)
        with monkeypatch.context() as patched:
            # The page's rows kept for no one-task read.
            patched.setattr(H, "_kept_task_rows", lambda conn, found, partial=False: [dict(r) for r in found])
            plain, more = status_page(api, monkeypatch, path)
            assert any(rereads_tasks(sql) for sql in statements_of(api, monkeypatch, path)), (
                "the control reads the rows again"
            )
        assert {k: v for k, v in plain.items() if k != "cursor"} == {k: v for k, v in kept.items() if k != "cursor"}
        assert more > statements


def test_a_list_page_reads_no_task_text_it_never_shows_and_answers_the_same(api, monkeypatch):
    # TIDY, Dec 1: GET /api/v2/tasks read `SELECT *` of every row on the page, each task's checkpoint (up to a page of
    # text) and body with it, then dropped both: 13,610 s a day in that one read. A brief page drops the criteria too.
    from backend import task_list_routes

    store = api.app.state.store
    with store.transaction() as c:
        X.bot(c, "builder", computer=False)
        X.pipeline(c)
        for k in range(6):
            task = X.new_task(c, X.ANA, f"Open task {k}", assignee="bot:builder" if k % 2 else X.ANA)
            c.execute(
                "UPDATE tasks SET checkpoint=?, acceptance=? WHERE id=?",
                ("Where I am. " * 500, '[{"text": "It ships"}]', task["id"]),
            )
    for path, left in (
        ("/api/v2/tasks?status=open", ("body", "checkpoint")),
        ("/api/v2/tasks?status=open&brief=true", ("body", "checkpoint", "acceptance")),
        ("/api/v2/tasks?status=open&sort=finished", ("body", "checkpoint")),
    ):
        status_page(api, monkeypatch, path)  # warm: the table checks each connection keeps
        slim, _ = status_page(api, monkeypatch, path)
        reads = [sql for sql in statements_of(api, monkeypatch, path) if " FROM tasks tasks" in sql]
        assert reads and all(f'"{column}"' not in sql and "SELECT *" not in sql for sql in reads for column in left)
        with monkeypatch.context() as patched:
            patched.setattr(task_list_routes, "LIST_LEAVE_OUT", ())
            patched.setattr(hubdb_reads, "_task_columns", lambda conn, leave_out: "*")
            whole, _ = status_page(api, monkeypatch, path)
        assert len(slim["tasks"]) == 6
        assert {k: v for k, v in slim.items() if k != "cursor"} == {k: v for k, v in whole.items() if k != "cursor"}
        assert ("acceptance_criteria" in slim["tasks"][0]) == ("acceptance" not in left)


def rereads_tasks(sql):
    """A read of task rows by id: all columns, or the waits' slim columns (waiting_on.SLIM_TASK_COLUMNS)."""
    return sql.startswith("SELECT ") and " FROM tasks WHERE id" in sql


def statements_of(api, monkeypatch, path):
    """The statements one read of `path` runs, as text."""
    import contextlib

    from backend.tests.helpers.statement_scope import measuring, recorder

    store, seen = api.app.state.store, []
    with monkeypatch.context() as patched:

        def traced(opened=store.read_transaction):
            @contextlib.contextmanager
            def borrowed():
                with opened() as c:
                    c.set_trace_callback(recorder(seen))
                    try:
                        yield c
                    finally:
                        c.set_trace_callback(None)

            return borrowed()

        patched.setattr(store, "read_transaction", traced)
        with measuring(seen):
            assert api.get(path, headers=headers("ana-test")).status_code == 200
    return [" ".join(sql.split()) for sql in seen]


def test_an_etag_is_of_the_values_never_their_key_order_and_takes_any_key_or_number():
    assert task_reads.etag("tasks", {"b": 1, "a": [2]}) == task_reads.etag("tasks", {"a": [2], "b": 1})
    assert task_reads.etag("tasks", {"a": 1}) != task_reads.etag("tasks", {"a": 2})
    assert task_reads.etag({7: "int key", "s": 2**70}) != task_reads.etag({7: "int key", "s": 2**70 + 1})
    assert task_reads.etag({"a": 1}).startswith('W/"')


def test_a_task_page_checks_each_comment_and_run_once(api, monkeypatch):
    """The page shows a comment in its comments and in its room, and a run in its runs and on the reply it wrote. Who
    may read each is worked out once a read."""
    from collections import Counter

    from backend import task_privacy

    size = 4
    with api.app.state.store.transaction() as c:
        row = H.task_create(c, "human:ana", "Release", "Checklist", "bot:ops", lint=False)
        c.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('rn','Mac','ana','th',?)", (H.now(),)
        )
        for n in range(size):
            asked = H.task_comment(c, "human:ana", row["id"], f"Please do {n}", wake=False)
            c.execute(
                "INSERT INTO jobs(id,message_id,bot_id,state,created_at,attempt_id) VALUES(?,?,'ops','completed',?,?)",
                (f"job-{n}", asked["id"], H.now(), f"run-{n}"),
            )
            c.execute(
                "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,"
                "trigger,task_id,exit) VALUES(?,?,'ops','rn',0,?,'completed',?,?,'task',?,'ok')",
                (f"run-{n}", f"job-{n}", f"th-{n}", H.now(), H.now(), row["id"]),
            )
            H.task_comment(c, "bot:ops", row["id"], f"Did {n}", wake=False, extra_refs={"turn_id": f"run-{n}"})

    asked_of = Counter()
    message, pages = task_privacy.message_readable, task_privacy.page_message_readable

    def checked(c, actor, m, current=False):
        asked_of[dict(m)["id"]] += 1
        return message(c, actor, m, current=current)

    looked = []
    monkeypatch.setattr(task_privacy, "message_readable", checked)
    monkeypatch.setattr(task_privacy, "page_message_readable", lambda *args: looked.append(1) or pages(*args))
    page = get(api, "tasks/" + row["id"])
    written = {m["id"] for m in page["comments"]}
    assert len(written) >= 2 * size and len(page["runs"]) == size
    assert written <= {m["id"] for m in page["messages"]} and written <= set(asked_of)
    # The work under way asks once more, of the newest run's own message.
    assert sum(asked_of.values()) <= len(asked_of) + 1, asked_of
    # The refs of each message once, then those of each run's one message, however many places name the run.
    assert len(looked) <= sum(asked_of.values()) + size, (len(looked), asked_of)


def test_a_kept_privacy_answer_is_one_readers_until_anything_is_written(api):
    """An owner signed in reads a private task's comment, the same person named by a job does not: the two are equal
    as text, and neither is given the other's answer. A write in the read decides again."""
    from backend import task_privacy
    from backend.visibility import direct_human_principal

    with api.app.state.store.transaction() as c:
        private = H.task_create(c, "human:cara", "Plan", "Secret", "human:cara", private=True, lint=False)
        said = H.task_comment(c, "human:cara", private["id"], "Words", wake=False)
        row = H._one(c, "SELECT * FROM messages WHERE id=?", (said["id"],))
        email = c.execute("SELECT email FROM humans WHERE id='ana'").fetchone()[0] or ""
        plain, signed_in = "human:ana", direct_human_principal("human:ana", role="owner", email=email)
        assert plain == signed_in

        def reads(reader):
            listed = [m["id"] for m in task_privacy.readable_messages(c, reader, [row])]
            assert listed == ([row["id"]] if task_privacy.stored_message_readable(c, reader, row) else [])
            return bool(listed)

        assert [reads(r) for r in (plain, signed_in, plain, signed_in)] == [False, True, False, True]
        runs = [H.run_principal("bot:ops", aid) for aid in ("run-a", "run-b")]
        assert task_privacy._answers(c, "message", runs[0]) is not task_privacy._answers(c, "message", runs[1])

        c.execute("UPDATE tasks SET private=0 WHERE id=?", (private["id"],))
        assert reads(plain) and reads(signed_in)
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (private["id"],))
        assert not reads(plain) and reads(signed_in)
