"""Page apps (docs/pages.md#apps): a version opts in to reading Tico, is served sealed with Tico's bridge and a key for
its viewer, and every call reads the viewer's rows cut to what the page's writer may also read. Page data is the
page's writers' to keep, and goes with the page.

What a page app writes (backend/page_app_writes.py): only what its version declares; its own data in the collections it
opens, as the viewer; Tico writes only after the viewer's own tap on a sheet Tico draws, once, as the viewer, while the
version is still current."""

import re

import pytest

from backend import page_apps as A, visuals as V
from backend.tests.helpers.api import headers, post  # noqa: F401  (fixtures)
from backend.tests.helpers.files import publish, turn
from backend.tests.helpers.pages import HTML, page, read
from backend.tests.helpers.visuals import VISUALS

KEY = re.compile(rb'<script data-tico-app="([^"]+)">')


@pytest.fixture(autouse=True)
def full(request, monkeypatch):
    if "api" in request.fixturenames:
        monkeypatch.setattr(request.getfixturevalue("api").app.state.store.settings, "visual_origin", VISUALS)


def app_page(api, who="ben-test", reads="tasks,store"):
    _, attempt = turn(api, who=who)
    made = page(api, attempt, app=f"reads={reads}")
    assert made.status_code == 200, made.text
    return attempt, made.json()["page"]


def served(api, fid, who="ben-test"):
    shown = read(api, fid, who).json()["page"]
    return shown, api.get(shown["src"])


def call(api, fid, version, key, op, who="ben-test", **args):
    return api.post(
        f"/api/v2/pages/{fid}/app",
        json={"version": version, "nonce": key, "op": op, "args": args},
        headers=headers(who),
    )


def test_an_app_is_its_own_version_served_sealed_with_a_key_only_while_current(api, monkeypatch):
    _, attempt = turn(api)
    plain = page(api, attempt).json()["page"]
    fid = plain["file_id"]
    # The same bytes with access declared are a new version; the same again is not; dropping it is another.
    again = page(api, attempt, app="reads=tasks,store")
    assert again.status_code == 200, again.text
    assert again.json()["page"]["version"] == 2
    assert page(api, attempt, app="reads=store,tasks").json()["page"]["version"] == 2
    assert page(api, attempt, app="reads=calendar").status_code == 422
    shown, r = served(api, fid)
    assert shown["app"] == {"reads": ["store", "tasks"]}
    rule = r.headers["content-security-policy"]
    assert "allow-same-origin" not in rule and rule.startswith("sandbox allow-scripts allow-forms")
    assert r.content.index(b"data-tico-app") < r.content.index(b"<title>")  # first in <head>, before the page's own
    # A plain page keeps its storage; an app is never the shared hosted copy.
    assert page(api, attempt).json()["page"]["version"] == 3
    shown, r = served(api, fid)
    assert "app" not in shown and b"data-tico-app" not in r.content
    assert "allow-same-origin" in r.headers["content-security-policy"]
    # An older app version still opens sealed, without a key.
    settings = api.app.state.store.settings
    key = V.key_for(api.app, settings)
    viewer = V.read(key, shown["src"].rsplit("/", 1)[1], principals=True)[0]
    old = api.get(VISUALS + "/visuals/" + V.mint(key, viewer, fid, 2))
    assert old.status_code == 200 and b"data-tico-app" not in old.content
    assert "allow-same-origin" not in old.headers["content-security-policy"]
    # With a shared hosted copy ready, a non-restricted (Everyone) plain page is sent there; an app version never is.
    # (A DM page starts Listed under Wave 1b, and Listed pages intentionally skip shared hosting.)
    opened = api.patch(f"/api/v2/pages/{fid}", json={"audience": {"everyone": True}}, headers=headers("ben-test"))
    assert opened.status_code == 200, opened.text
    from backend import tico_storage

    with monkeypatch.context() as m:
        m.setattr(tico_storage, "visual_link", lambda *a, **k: "https://files.acme.test/copy")
        hosted = api.get(VISUALS + "/visuals/" + V.mint(key, viewer, fid, 3), follow_redirects=False)
        assert hosted.status_code == 302 and hosted.headers["location"] == "https://files.acme.test/copy"
        sealed = api.get(VISUALS + "/visuals/" + V.mint(key, viewer, fid, 2), follow_redirects=False)
        assert sealed.status_code == 200 and "allow-same-origin" not in sealed.headers["content-security-policy"]
    # An app's live tags are never filled for its viewer: it reads only through the bridge, cut to its writer's reach.
    tagged = HTML.replace(b"</body>", b'<tico-tasks waiting-on="viewer"></tico-tasks></body>')
    page(api, attempt, data=tagged, app="reads=tasks")
    _, r = served(api, fid)
    assert b"<tico-tasks" in r.content and b"tico-live" not in r.content


def test_calls_read_the_viewers_rows_cut_to_the_writers_and_stop_with_the_version(api, monkeypatch):
    attempt, made = app_page(api)
    fid, version = made["file_id"], made["version"]
    _, r = served(api, fid)
    key = KEY.search(r.content).group(1).decode()
    shared = post(api, "tasks", {"owner": "ops", "title": "Acme renewal", "body": "x"}, "ben-test")
    mine = post(api, "tasks", {"owner": "ben", "title": "Ben salary review", "body": "x", "private": True}, "ben-test")
    assert api.get(f"/api/v2/tasks/{mine['id']}", headers=headers("ben-test")).status_code == 200

    me = call(api, fid, version, key, "me")
    assert me.status_code == 200, me.text
    assert me.json()["result"]["actor"].startswith("human:")
    rows = call(api, fid, version, key, "query", kind="tasks", limit=200).json()["result"]["rows"]
    ids = {t["id"] for t in rows}
    # ben reads both; the page's writer (the ops agent) cannot read ben's private task, so the app never sees it
    assert shared["id"] in ids and mine["id"] not in ids
    assert "body" not in rows[0]  # the listed fields (and their names), never a task's words

    # Undeclared reads, another viewer's key, a stranger, a bad key: refused.
    assert call(api, fid, version, key, "query", kind="files").json()["error"]["code"] == "not_declared"
    assert call(api, fid, version, key, "me", who="ana-test").status_code in (403, 404)
    assert call(api, fid, version, key, "me", who="cara-test").status_code == 404
    assert call(api, fid, version, key[:-2] + "xx", "me").status_code == 403
    assert call(api, fid, version, key, "drop").status_code == 422

    # The writer gone: nothing is read for them.
    with monkeypatch.context() as m:
        m.setattr(A.visuals, "token_reader", lambda *a: None)
        assert call(api, fid, version, key, "me").json()["error"]["code"] == "writer_gone"

    # A new version: the old frame's calls are refused.
    page(api, attempt, data=HTML.replace(b"42", b"43"), app="reads=tasks,store")
    assert call(api, fid, version, key, "me").json()["error"]["code"] == "version_replaced"
    # Archived: the app is stopped.
    _, r = served(api, fid)
    key = KEY.search(r.content).group(1).decode()
    assert call(api, fid, version + 1, key, "me").status_code == 200
    archived = api.patch(f"/api/v2/pages/{fid}", json={"archived": True}, headers=headers(attempt["token"]))
    assert archived.status_code == 200, archived.text
    assert call(api, fid, version + 1, key, "me").json()["error"]["code"] == "app_stopped"


def test_filters_open_and_contacts_hold_to_both_readers(api, monkeypatch):
    _, made = app_page(api, reads="tasks,files,pages,contacts")
    fid, version = made["file_id"], made["version"]
    _, r = served(api, fid)
    key = KEY.search(r.content).group(1).decode()
    shared = post(api, "tasks", {"owner": "ops", "title": "Acme renewal", "body": "x"}, "ben-test")
    mine = post(api, "tasks", {"owner": "ben", "title": "Ben salary review", "body": "x", "private": True}, "ben-test")

    def result(op, **args):
        answer = call(api, fid, version, key, op, **args)
        assert answer.status_code == 200, answer.text
        return answer.json()["result"]

    # A list on a task the writer cannot read says nothing of what links to it.
    for kind in ("pages", "files"):
        assert result("query", kind=kind, task=mine["id"]) == {"rows": [], "next": None}
        assert "rows" in result("query", kind=kind, task=shared["id"])
    # open answers only for a declared kind both may read.
    assert result("open", ref="task:" + shared["id"]) == {"href": "/task/" + shared["id"]}
    assert call(api, fid, version, key, "open", ref="task:" + mine["id"]).status_code == 404
    assert call(api, fid, version, key, "open", ref="file:nope").status_code == 404
    # A page that Ben reads but the app's writer (ops as itself) cannot read is not the app's to open either:
    # test a pre-migration inherited DM page (audience=None), which ops cannot open without an active turn.
    inherited = api.patch(f"/api/v2/pages/{fid}", json={"audience": None}, headers=headers("ben-test"))
    assert inherited.status_code == 200, inherited.text
    assert call(api, fid, version, key, "open", ref="page:" + fid).status_code == 404
    assert call(api, fid, version, key, "open", ref="page:nope").status_code == 404
    assert call(api, fid, version, key, "open", ref="nowhere").status_code == 422
    assert result("query", kind="contacts")["rows"] == []
    assert call(api, fid, version, key, "query", kind="contacts", type="nope").status_code == 404
    assert call(api, fid, version, key, "query", kind="contacts", cursor="bad").status_code == 422
    # A contact's cursor carries its name, so it goes on whole, however long the name.
    asked = {}
    from backend.entities import store as ES

    real_find = ES.find
    monkeypatch.setattr(ES, "find", lambda *a, **k: asked.update(k) or real_find(*a, **k))
    long = "x" * 300
    call(api, fid, version, key, "query", kind="contacts", cursor=long)
    assert asked["after"] == long
    assert call(api, fid, version, key, "query", kind="kpis").json()["error"]["code"] == "not_declared"


def test_open_takes_a_page_as_a_page_and_never_an_archived_one(api, monkeypatch):
    attempt, made = app_page(api, reads="pages,files")
    fid = made["file_id"]
    notes = publish(api, attempt, name="notes.md", text="# Acme notes")
    assert notes.status_code == 200, notes.text
    other = notes.json()["file"]["id"]
    apps = api.app.state.page_apps
    monkeypatch.setattr(apps.files, "visible", lambda *a: True)  # both readers see both: only kind and state decide

    def href(ref):
        with api.app.state.store.read() as c:
            try:
                return apps.href(c, None, None, ["pages", "files"], ref)
            except A.Problem as e:
                return e.status

    assert href("page:" + fid) == "/library/files?file=" + fid
    assert href("file:" + other) == "/library/files?file=" + other
    assert href("page:" + other) == 404  # a file that is no page is not opened as one
    archived = api.patch(f"/api/v2/pages/{fid}", json={"archived": True}, headers=headers(attempt["token"]))
    assert archived.status_code == 200, archived.text
    assert href("page:" + fid) == 404


def test_rate_holds_twenty_a_second_per_frame():
    rate = A.Rate()
    assert all(rate.take("k", now=10.0 + i / 100) for i in range(20))
    assert not rate.take("k", now=10.5) and rate.take("other", now=10.5)
    assert rate.take("k", now=11.01)


def test_page_data_is_its_writers_to_keep_the_app_reads_it_and_it_goes_with_the_page(api, monkeypatch):
    attempt, made = app_page(api, who="ana-test")
    fid, version = made["file_id"], made["version"]
    token = attempt["token"]
    url = f"/api/v2/pages/{fid}/data"

    put = api.put(url + "/spend/2026-11-24", json={"data": {"meta": 120}}, headers=headers(token))
    assert put.status_code == 200, put.text
    assert put.json()["row"]["data"] == {"meta": 120} and put.json()["row"]["updated_by"].startswith("bot:")
    api.put(url + "/spend/2026-11-25", json={"data": {"meta": 90}}, headers=headers(token))
    listed = api.get(url, params={"collection": "spend", "limit": 1}, headers=headers(token)).json()
    assert [r["id"] for r in listed["rows"]] == ["2026-11-24"] and listed["next"] == "2026-11-24"
    nxt = api.get(url, params={"collection": "spend", "after": listed["next"]}, headers=headers(token)).json()
    assert [r["id"] for r in nxt["rows"]] == ["2026-11-25"] and nxt["next"] is None
    assert (
        api.put(url + "/spend/x", json={"data": "a" * (A.DATA_ROW_MAX + 1)}, headers=headers(token)).status_code == 413
    )
    assert api.put(url + "/Bad Name/x", json={"data": 1}, headers=headers(token)).status_code == 422
    assert api.get(url + "/spend/2026-11-24", headers=headers("cara-test")).status_code == 404

    # the app reads it through store
    _, r = served(api, fid, who="ana-test")
    key = KEY.search(r.content).group(1).decode()
    got = call(api, fid, version, key, "store.get", who="ana-test", collection="spend", id="2026-11-25").json()
    assert got["result"]["row"]["data"] == {"meta": 90}
    assert (
        len(call(api, fid, version, key, "store.list", who="ana-test", collection="spend").json()["result"]["rows"])
        == 2
    )
    odd = call(api, fid, version, key, "store.list", who="ana-test", collection="spend", limit="many")
    assert odd.status_code == 200 and len(odd.json()["result"]["rows"]) == 2  # an odd limit is the default one

    with monkeypatch.context() as m:
        m.setattr(A.page_links, "may_write", lambda c, auth, who, row: not who.actor.startswith("bot:"))
        gone = call(api, fid, version, key, "store.list", who="ana-test", collection="spend")
        assert gone.json()["error"]["code"] == "writer_gone"

    removed = api.delete(url + "/spend/2026-11-25", headers=headers(token))
    assert removed.status_code == 200 and removed.json() == {"removed": True}

    # Hard delete takes the rows with the page.
    api.app.state.blobs._fresh.clear()
    assert api.delete("/api/v2/files/" + fid, headers=headers("ana-test")).status_code == 200
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM page_app_rows WHERE page_id=?", (fid,)).fetchone()[0] == 0


def test_a_page_keeps_at_most_its_rows(api, monkeypatch):
    attempt, made = app_page(api)
    url = f"/api/v2/pages/{made['file_id']}/data/notes/"
    monkeypatch.setattr(A, "DATA_ROWS_MAX", 2)
    token = attempt["token"]
    assert [api.put(url + n, json={"data": n}, headers=headers(token)).status_code for n in ("a", "b", "c")] == [
        200,
        200,
        413,
    ]
    again = api.put(url + "a", json={"data": "again"}, headers=headers(token))
    assert again.status_code == 200, again.text  # rewriting a row is no new one


def test_bridge_goes_after_head_and_never_before_the_doctype():
    script = b'<script data-tico-app="k">'
    assert A.with_bridge(b"<!doctype html><html><head><title>x</title>", "k").startswith(
        b"<!doctype html><html><head>" + script
    )
    assert A.with_bridge(b"<!DOCTYPE html><p>hi", "k").startswith(b"<!DOCTYPE html>" + script)
    assert A.with_bridge(b"<p>hi", "k").startswith(script)
    # Tag-like text in a script or comment is never taken for the page's <head>.
    tricky = b"<!doctype html><html><script>var a='<head>'</script>"
    assert A.with_bridge(tricky, "k") == b"<!doctype html><html>" + A.with_bridge(b"", "k") + tricky[21:]
    commented = b"<!-- <head> --><html><head><title>x</title>"
    assert A.with_bridge(commented, "k").startswith(b"<!-- <head> --><html><head>" + script)
    quoted = b"<html data-x=\"a>b\"><head data-y='c>d'><title>x</title>"
    assert A.with_bridge(quoted, "k").startswith(b"<html data-x=\"a>b\"><head data-y='c>d'>" + script)
    assert A.parse("reads=tasks; reads=files") == '{"reads":["files","tasks"]}' and A.parse("  ") is None


WRITES = "reads=tasks writes=comment,move,store:notes"


def writing_app(api, app=WRITES, data=HTML):
    """An app page on a task its writer (ops) works and the viewer (ben) reads: (attempt, page, task id)."""
    tid = post(api, "tasks", {"title": "Refresh the summer ads", "owner": "ops"})["id"]
    _, attempt = turn(api)
    made = page(api, attempt, app=app, data=data, task=tid)
    assert made.status_code == 200, made.text
    return attempt, made.json()["page"], tid


def write_call(api, fid, version, op, args, token="ben-test", actor="human:ben", expected=200):
    key = V.key_for(api.app, api.app.state.store.settings)
    body = {"version": version, "nonce": A.nonce(key, actor, fid, version), "op": op, "args": args}
    r = api.post(f"/api/v2/pages/{fid}/app", json=body, headers=headers(token))
    assert r.status_code == expected, r.text
    return r.json()


def comments(api, tid):
    found = api.get(f"/api/v2/tasks/{tid}/comments", headers=headers("ben-test")).json()["comments"]
    return [(m["sender_id"], m["body"]) for m in found]


def test_writes_are_declared_with_the_version_and_a_change_of_them_is_a_new_version(api):
    assert A.parse("reads=tasks writes=store:notes,comment;writes=move") == (
        '{"reads":["tasks"],"writes":["comment","move","store:notes"]}'
    )
    assert A.parse("reads=tasks") == '{"reads":["tasks"]}'  # a reads-only app keeps its stored form
    for bad in ("writes=delete", "writes=approve", "writes=store:Bad!", "writes=email"):
        try:
            A.parse(bad)
            raise AssertionError(bad)
        except A.Problem as exc:
            assert exc.status == 422
    attempt, first, tid = writing_app(api)
    assert first["app"] == {"reads": ["tasks"], "writes": ["comment", "move", "store:notes"]}
    again = page(api, attempt, app="reads=tasks writes=comment,store:notes", task=tid).json()["page"]
    assert again["version"] == first["version"] + 1  # same bytes, other writes: its own version and approval


def test_viewers_write_the_page_data_the_version_opens_and_each_row_names_who_wrote_it(api):
    _, made, _ = writing_app(api)
    fid, v = made["file_id"], made["version"]
    row = write_call(api, fid, v, "store.set", {"collection": "notes", "id": "n1", "data": {"text": "Tired creative"}})
    assert row["result"]["row"]["updated_by"] == "human:ben"
    stored = api.get(f"/api/v2/pages/{fid}/data/notes/n1", headers=headers("ben-test")).json()["row"]
    assert stored["data"] == {"text": "Tired creative"} and stored["updated_by"] == "human:ben"
    theirs = write_call(
        api, fid, v, "store.set", {"collection": "notes", "id": "n2", "data": 1}, "cara-test", "human:cara"
    )
    assert theirs["result"]["row"]["updated_by"] == "human:cara"
    # A collection the version did not open, and another viewer's frame key, write nothing.
    refused = write_call(api, fid, v, "store.set", {"collection": "votes", "id": "x", "data": 1}, expected=403)
    assert refused["error"]["code"] == "not_declared"
    write_call(api, fid, v, "store.set", {"collection": "notes", "id": "n3", "data": 1}, "cara-test", "human:ben", 403)
    assert write_call(api, fid, v, "store.rm", {"collection": "notes", "id": "n1"})["result"] == {"removed": True}


def test_an_act_writes_nothing_until_the_viewer_taps_then_once_as_the_viewer(api):
    _, made, tid = writing_app(api)
    fid, v = made["file_id"], made["version"]
    act = {"actions": [{"kind": "comment", "payload": {"task": tid, "text": "Angle B is tired"}}]}
    token = post(api, "me/tokens", {"label": "Page viewer"}, token="ben-test")["token"]
    held = write_call(api, fid, v, "act", act, token=token)["result"]
    # The sheet's line is Tico's own name for the task, with exactly the text that will be posted.
    (line,) = held["lines"]
    assert line["kind"] == "comment" and line["detail"] == "Angle B is tired"
    assert line["label"].startswith("Comment on #") and line["label"].endswith(" Refresh the summer ads")
    assert ("human:ben", "Angle B is tired") not in comments(api, tid)
    # Someone else's tap, and a cancel, run nothing; the cancelled key is spent.
    other = api.post(f"/api/v2/pages/{fid}/app/act", json={"key": held["key"], "confirm": True}, headers=headers())
    assert other.status_code == 409
    done = api.post(f"/api/v2/pages/{fid}/app/act", json={"key": held["key"], "confirm": True}, headers=headers(token))
    assert done.json() == {"status": "done", "items": [{"ok": True, "error": None}]}, done.text
    assert ("human:ben", "Angle B is tired") in comments(api, tid)
    again = api.post(
        f"/api/v2/pages/{fid}/app/act", json={"key": held["key"], "confirm": True}, headers=headers("ben-test")
    )
    assert again.status_code == 409  # a key works once
    assert comments(api, tid).count(("human:ben", "Angle B is tired")) == 1


def test_only_declared_kinds_are_asked_and_a_new_version_cancels_a_waiting_sheet(api):
    attempt, made, tid = writing_app(api)
    fid, v = made["file_id"], made["version"]
    undeclared = {"actions": [{"kind": "task", "payload": {"title": "Make more ads"}}]}
    assert write_call(api, fid, v, "act", undeclared, expected=403)["error"]["code"] == "not_declared"
    unknown = {"actions": [{"kind": "approve", "payload": {"task": tid}}]}
    assert write_call(api, fid, v, "act", unknown, expected=403)["error"]["code"] == "not_declared"
    act = {"actions": [{"kind": "comment", "payload": {"task": tid, "text": "Ship it"}}]}
    held = write_call(api, fid, v, "act", act)["result"]
    page(api, attempt, app=WRITES, data=HTML.replace(b"42", b"43"), task=tid)  # a new version is out
    late = tap(api, fid, held["key"])
    assert late.json() == {"status": "cancelled", "items": []}, late.text
    assert ("human:ben", "Ship it") not in comments(api, tid)


def tap(api, fid, key, who="ben-test"):
    return api.post(f"/api/v2/pages/{fid}/app/act", json={"key": key, "confirm": True}, headers=headers(who))


def test_a_move_never_closes_and_a_task_changed_after_the_sheet_is_not_moved_blind(api):
    _, made, tid = writing_app(api)
    fid, v = made["file_id"], made["version"]
    with api.app.state.store.read() as c:
        stages = c.execute(
            "SELECT s.id, s.name, s.kind FROM stages s JOIN tasks t ON t.pipeline_id=s.pipeline_id WHERE t.id=?", (tid,)
        ).fetchall()
    closed = next(s for s in stages if s["kind"] == "closed")
    done = next(s for s in stages if s["kind"] == "done")
    close = {"actions": [{"kind": "move", "payload": {"task": tid, "to": closed["name"]}}]}
    assert write_call(api, fid, v, "act", close, expected=403)["error"]["code"] == "forbidden"
    move = {"actions": [{"kind": "move", "payload": {"task": tid, "to": done["name"].upper()}}]}
    held = write_call(api, fid, v, "act", move)["result"]
    assert held["lines"][0]["label"].endswith(" to " + done["name"])
    with api.app.state.store.transaction() as c:  # the task changes while the sheet waits
        c.execute("UPDATE tasks SET version=version+1 WHERE id=?", (tid,))
    late = tap(api, fid, held["key"])
    assert late.status_code == 409 and late.json()["error"]["code"] == "changed"


def test_a_rejected_ask_records_nothing(api):
    _, made, _ = writing_app(api, app="reads=tasks writes=task")
    fid, v = made["file_id"], made["version"]
    with api.app.state.store.read() as c:
        before = c.execute("SELECT COUNT(*) FROM refusals").fetchone()[0]
    ask = {"actions": [{"kind": "task", "payload": {"title": "More ads", "pipeline": "No such pipeline"}}]}
    assert write_call(api, fid, v, "act", ask, expected=404)["error"]["code"] == "not_found"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM refusals").fetchone()[0] == before


def test_a_tag_is_named_as_tico_names_it_and_never_a_template(api):
    _, made, _ = writing_app(api, app="reads=tasks writes=tag")
    fid, v = made["file_id"], made["version"]
    post(api, "tags", {"key": "client:acme", "label": "Acme"})
    post(api, "tags", {"key": "launch-kit", "is_template": True})
    asking = lambda name: {"actions": [{"kind": "tag", "payload": {"file": fid, "tag": name}}]}  # noqa: E731
    assert write_call(api, fid, v, "act", asking("client:nobody"), expected=404)["error"]["code"] == "not_found"
    assert write_call(api, fid, v, "act", asking("launch-kit"), expected=422)["error"]["code"] == "validation"
    held = write_call(api, fid, v, "act", asking("Client:Acme"))["result"]
    assert held["lines"][0]["label"].endswith(" with client:acme")
    done = tap(api, fid, held["key"])
    assert done.json()["status"] == "done", done.text
    tags = api.get(f"/api/v2/files/{fid}/info", headers=headers("ben-test")).json()["file"]["tags"]
    assert [t["key"] for t in tags] == ["client:acme"]


def test_a_task_renamed_while_the_sheet_waits_is_asked_again(api):
    _, made, tid = writing_app(api)
    fid, v = made["file_id"], made["version"]
    ask = {"actions": [{"kind": "comment", "payload": {"task": tid, "text": "Ship it"}}]}
    held = write_call(api, fid, v, "act", ask)["result"]
    with api.app.state.store.transaction() as c:  # the viewer saw the old title
        c.execute("UPDATE tasks SET title='Refresh the winter ads' WHERE id=?", (tid,))
    late = tap(api, fid, held["key"])
    assert late.status_code == 409 and late.json()["error"]["code"] == "changed", late.text
    assert ("human:ben", "Ship it") not in comments(api, tid)
