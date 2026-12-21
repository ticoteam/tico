"""Visual replies 1/4 (Dev 245): a visual attached to a chat reply or a task comment, its clean-up, its signed
cookie-free address and who may open it. Spec tests 1-4, 18, 19 and 22 (Product roadmap "Visual replies")."""

import base64
import json
import pathlib
import re
from dataclasses import replace

import pytest

from backend import needs_share
from backend import visuals as V
from backend.auth import Identity
from backend.blobs import register
from backend.modules.channels.mail import postal_mail
from backend.tests.helpers.api import assign, claim, headers, post, ready, restrict, runner  # noqa: F401  (fixtures)
from backend.tests.helpers.files import publish, turn
from backend.tests.helpers.page_audience import edit
from backend.tests.helpers.pages import page
from backend.tests.helpers.events import live  # noqa: F401  (fixture)
from backend.tests.helpers.visuals import PNG, VISUALS, bot_reply, media_settled, task_with_file, visual_on_task, wav

PER_PAGE = 1  # statements one more page attachment may add to a timeline read: its checks read what was batched
DOT = "data:image/png;base64," + base64.b64encode(PNG).decode()


@pytest.fixture(autouse=True)
def full(request, monkeypatch):
    """Visual replies show in full on a separate visual address; the fallback tests (test_visuals_fallback.py) and
    the ones here that need none take it away again."""
    if "api" in request.fixturenames:
        monkeypatch.setattr(request.getfixturevalue("api").app.state.store.settings, "visual_origin", VISUALS)


def png(api, attempt, name="chart.png", data=PNG):
    made = publish(api, attempt, name=name, text=None, content_base64=base64.b64encode(data).decode())
    assert made.status_code == 200, made.text
    return made.json()["file"]["id"], 1


def test_a_bots_chat_reply_carries_a_titled_versioned_visual_and_reading_returns_it(api):
    """Spec 1: stored as a versioned file on that conversation with its title; reading the message returns it."""
    _, attempt = turn(api)
    fid, _ = png(api, attempt)
    sent = bot_reply(api, attempt, attachments=[{"ref": f"{fid}@1", "title": "Weekly signups"}])
    assert sent.status_code == 200, sent.text
    message = sent.json()
    for read in (
        api.get("/api/v2/messages/" + message["id"], headers=headers("ben-test")).json(),
        next(
            m
            for m in api.get(
                f"/api/v2/conversations/{message['conversation_id']}/messages", headers=headers("ben-test")
            ).json()["messages"]
            if m["id"] == message["id"]
        ),
    ):
        [item] = read["refs"]["attachments"]
        assert (item["file_id"], item["version"], item["title"], item["kind"]) == (fid, 1, "Weekly signups", "image")
        assert (item["name"], item["content_type"], item["size"]) == ("chart.png", "image/png", len(PNG))
        assert item["url"] == f"/api/v2/files/{fid}?v=1" and item["current_version"] == 1 and not item["removed"]
        assert item["src"].startswith(VISUALS + "/visuals/")
    with api.app.state.store.read() as c:
        row = c.execute("SELECT scope FROM bot_files WHERE id=?", (fid,)).fetchone()
    assert row["scope"] == "conversation:" + message["conversation_id"]


def test_thread_history_and_the_file_info_carry_a_pages_address_for_a_reader_who_may_open_it(api):
    """History agrees with the live stream and a send's answer: a page on a bot's reply has its `src` in the thread
    timeline too, so it shows live after a reload. A page a message only points at gets one from its info read
    (`visual_src`, for its current version); a reader the file is hidden from gets a 404."""
    _, attempt = turn(api)
    made = publish(api, attempt, name="plan.html", text="<p>plan</p>")
    assert made.status_code == 200, made.text
    fid = made.json()["file"]["id"]
    sent = bot_reply(api, attempt, attachments=[{"ref": f"{fid}@1", "title": "Plan"}]).json()
    timeline = api.get(f"/api/v2/threads/{sent['conversation_id']}/timeline?flat=1", headers=headers("ben-test"))
    assert timeline.status_code == 200, timeline.text
    [item] = next(m for m in timeline.json()["messages"] if m["id"] == sent["id"])["refs"]["attachments"]
    assert item["kind"] == "page" and item["src"].startswith(VISUALS + "/visuals/")
    assert api.get(item["src"]).status_code == 200
    info = api.get(f"/api/v2/files/{fid}/info", headers=headers("ben-test"))
    assert info.status_code == 200, info.text
    assert info.json()["file"]["visual_src"].startswith(VISUALS + "/visuals/")
    assert api.get(info.json()["file"]["visual_src"]).status_code == 200
    assert api.get(f"/api/v2/files/{fid}/info", headers=headers("cara-test")).status_code == 404
    picture, _ = png(api, attempt)
    assert "visual_src" not in api.get(f"/api/v2/files/{picture}/info", headers=headers("ben-test")).json()["file"]


def test_a_page_of_history_reads_its_files_together_not_once_per_attachment(api, monkeypatch):
    """The timeline decorates every visual on a page of messages (up to 50): its files, versions and page audiences
    are read one query per table, not one each per attachment (review of #5198: 50 page attachments took ~766
    statements). Each attachment's read check then answers from what was read, for HTML files, pages and pages with
    an audience alike."""
    _, attempt = turn(api)
    seen, real = [], V.decorate

    def traced(c, *args, **kwargs):
        c.set_trace_callback(seen.append)
        try:
            return real(c, *args, **kwargs)
        finally:
            c.set_trace_callback(None)

    monkeypatch.setattr(V, "decorate", traced)
    lookups = (
        "SELECT * FROM bot_files WHERE id=",
        "SELECT * FROM bot_file_versions WHERE file_id=",
        "SELECT audience FROM pages",
        "SELECT f.id,f.id FROM bot_files f JOIN pages p",  # the pages a version's blob belongs to
    )
    counts, conversation = [], None
    for done, total in ((0, 2), (2, 12)):
        for i in range(done, total):
            # an HTML file, a page (a `pages` row) and a page with an audience, in turn
            if i % 3:
                made = page(api, attempt, name=f"page{i}.html", data=f"<p>page {i}</p>".encode())
                fid = made.json()["page"]["file_id"]
            else:
                made = publish(api, attempt, name=f"page{i}.html", text=f"<p>page {i}</p>")
                fid = made.json()["file"]["id"]
            assert made.status_code == 200, made.text
            sent = bot_reply(api, attempt, attachments=[{"ref": f"{fid}@1", "title": f"P{i}"}])
            assert sent.status_code == 200, sent.text
            conversation = sent.json()["conversation_id"]
            if i % 3 == 2:
                edit(api, fid, {"people": ["ben"]})
        seen.clear()
        timeline = api.get(f"/api/v2/threads/{conversation}/timeline?flat=1", headers=headers("ben-test"))
        assert timeline.status_code == 200, timeline.text
        shown = [a for m in timeline.json()["messages"] for a in (m.get("refs") or {}).get("attachments") or []]
        assert len(shown) == total and all(a["kind"] == "page" and a["src"] for a in shown)
        plain = [" ".join(sql.split()) for sql in seen]
        counts.append((len(plain), sum(1 for sql in plain if sql.startswith(lookups))))
    (few, few_lookups), (many, many_lookups) = counts
    print("statements for 2 and 12 pages:", counts)
    if (many - few) / 10 > PER_PAGE:  # what grew, to name it in the failure
        print("\n".join(sorted(seen)))
    assert many_lookups == few_lookups, counts
    assert (many - few) / 10 <= PER_PAGE, counts


def test_a_chat_reply_cannot_attach_a_file_from_another_conversation(api):
    _, attempt = turn(api)
    fid, _ = png(api, attempt)
    _, other = turn(api, bot="cpo", who="cara-test")
    sent = bot_reply(api, other, to="human:cara", attachments=[f"{fid}@1"])
    assert sent.status_code == 404, sent.text


def test_a_task_comment_page_gets_its_local_images_embedded_and_reports_nothing_unembedded(api):
    """Spec 2: a page whose two images are embedded data: URIs stays as it is and reports zero unembedded."""
    page = f'<html><body><img src="{DOT}"><div style="background:url({DOT})"></div></body></html>'
    tid, fid, number = task_with_file(api, private=False, text=page)
    r = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={"text": "See the page", "attachments": [{"ref": f"{fid}@{number}", "title": "Funnel"}]},
        headers=headers("ben-test"),
    )
    assert r.status_code == 200, r.text
    assert r.json()["visuals"] == [{"ref": f"{fid}@{number}", "kind": "page", "unembedded": []}]
    [item] = r.json()["comment"]["refs"]["attachments"]
    assert item["title"] == "Funnel" and item["kind"] == "page" and item["version"] == number


def test_a_page_posts_as_written_and_an_svg_remote_reference_is_named_and_removed(api):
    """A page runs as its author wrote it: its scripts and outside loads stay, and the version posted is the one given.
    An SVG is still cleaned: the attach result names each remote reference and the version posted loads nothing."""
    page = (
        '<html><head><link rel="stylesheet" href="https://cdn.example/a.css"></head><body>'
        '<button onclick="go()">Go</button><script src="https://js.example/x.js"></script></body></html>'
    )
    tid, fid, number = task_with_file(api, private=False, text=page)
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg"><image href="https://img.example/a.png"/>'
        '<script>steal()</script><rect width="1" height="1"/></svg>'
    )
    made = api.post(f"/api/v2/tasks/{tid}/files", json={"name": "logo.svg", "text": svg}, headers=headers("ben-test"))
    assert made.status_code == 200, made.text
    sid = made.json()["file_id"]
    r = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={"text": "Page", "attachments": [f"{fid}@{number}", f"{sid}@1"]},
        headers=headers("ben-test"),
    )
    assert r.status_code == 200, r.text
    assert r.json()["visuals"] == [
        {"ref": f"{fid}@{number}", "kind": "page", "unembedded": []},
        {"ref": f"{sid}@2", "kind": "svg", "unembedded": ["https://img.example/a.png"]},
    ]
    [shown, drawn] = r.json()["comment"]["refs"]["attachments"]
    assert shown["version"] == number and drawn["version"] == 2  # the cleaned SVG is the version posted
    stored = api.get(f"/api/v2/files/{fid}/versions/{number}", headers=headers("ben-test"))
    assert stored.content == page.encode()
    cleaned = api.get(f"/api/v2/files/{sid}/versions/2", headers=headers("ben-test")).content
    assert V.loading_references(cleaned) == [] and b"<script" not in cleaned


def test_over_the_limit_or_another_type_is_a_plain_file_never_a_visual(api, monkeypatch):
    """Spec 4: too big, or a type that is not a visual, is a file chip; a refused name is a plain refusal."""
    monkeypatch.setitem(V.LIMITS, "page", 10)
    tid, fid, number = task_with_file(api, private=False, text="<p>" + "x" * 50 + "</p>")
    tid2, fid2, number2 = task_with_file(api, private=False, name="notes.csv", text="a,b")
    for t, f, n in ((tid, fid, number), (tid2, fid2, number2)):
        r = api.post(
            f"/api/v2/tasks/{t}/comments", json={"text": "x", "attachments": [f"{f}@{n}"]}, headers=headers("ben-test")
        )
        assert r.status_code == 200, r.text
        [item] = r.json()["comment"]["refs"]["attachments"]
        assert item["kind"] == "file" and "src" not in item
    # Bytes that are not the picture their name says: a chip.
    assert V.kind_of("image/png", 10, b"GIF89a....") == "file" and V.kind_of("application/zip", 1) == "file"


def test_six_attachments_come_back_all_in_order(api):
    tid = post(api, "tasks", {"owner": "ops", "title": "Six", "body": "x", "private": False}, "ben-test")["id"]
    refs = []
    for i in range(6):
        made = api.post(
            f"/api/v2/tasks/{tid}/files",
            json={"name": f"p{i}.html", "text": f"<p>{i}</p>"},
            headers=headers("ben-test"),
        ).json()
        refs.append({"ref": f"{made['file_id']}@{made['version']}", "title": f"Page {i}"})
    r = api.post(f"/api/v2/tasks/{tid}/comments", json={"text": "x", "attachments": refs}, headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    wanted = [(a["ref"], a["title"], "page") for a in refs]
    comment = next(
        m
        for m in api.get(f"/api/v2/tasks/{tid}/comments", headers=headers("ben-test")).json()["comments"]
        if m["id"] == r.json()["comment"]["id"]
    )
    for read in (r.json()["comment"], comment):
        items = read["refs"]["attachments"]
        assert [(a["ref"], a["title"], a["kind"]) for a in items] == wanted
        assert all(a["src"].startswith(VISUALS + "/visuals/") for a in items)


def test_a_private_tasks_visual_is_refused_to_a_reader_without_access(api):
    """Spec 18: the message, the file and the direct link are each refused."""
    tid, fid, comment = visual_on_task(api, private=True)
    [item] = comment["refs"]["attachments"]
    assert api.get(item["src"]).status_code == 200  # the reader's own address works
    for path in (
        f"/api/v2/messages/{comment['id']}",
        f"/api/v2/tasks/{tid}/comments",
        f"/api/v2/files/{fid}",
        f"/api/v2/files/{fid}/versions/{item['version']}",
    ):
        assert api.get(path, headers=headers("cara-test")).status_code in (403, 404), path
    # A token minted for a reader without access opens nothing.
    forged = V.mint(api.app.state.visual_key, "human:cara", fid, item["version"])
    assert api.get("/visuals/" + forged).status_code == 404
    # A tampered token opens nothing.
    assert api.get(item["src"][:-3] + "abc").status_code == 404


def test_a_non_private_tasks_visual_is_open_to_its_readers(api):
    tid, fid, comment = visual_on_task(api, private=False)
    listed = api.get(f"/api/v2/tasks/{tid}/comments", headers=headers("cara-test"))
    assert listed.status_code == 200
    [item] = next(m for m in listed.json()["comments"] if m["id"] == comment["id"])["refs"]["attachments"]
    assert api.get(item["src"]).status_code == 200
    page = api.get(f"/api/v2/tasks/{tid}", headers=headers("cara-test")).json()  # the task page reads them too
    [item] = next(m for m in page["comments"] if m["id"] == comment["id"])["refs"]["attachments"]
    assert api.get(item["src"]).status_code == 200


def test_a_reader_who_loses_access_loses_the_address_on_the_next_request(api):
    tid, fid, comment = visual_on_task(api, private=False)
    src = comment["refs"]["attachments"][0]["src"]
    assert api.get(src).status_code == 200
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_files SET archived=1 WHERE id=?", (fid,))
    assert api.get(src).status_code == 404
    listed = api.get(f"/api/v2/tasks/{tid}/comments", headers=headers("ben-test")).json()["comments"]
    [item] = next(m for m in listed if m["id"] == comment["id"])["refs"]["attachments"]
    assert item["removed"] and "src" not in item


def test_a_reader_taken_off_a_private_task_is_refused_the_next_range_with_their_old_address(api):
    """The claim Review 2 and Security lean on: the address is checked against the reader's access on every request,
    each byte range included, so losing access ends it at once, not when the token expires."""
    tid = post(api, "tasks", {"owner": "ops", "title": "Cara's chart", "body": "x", "private": True}, "cara-test")["id"]
    made = api.post(
        f"/api/v2/tasks/{tid}/files",
        json={"name": "chart.png", "content_base64": base64.b64encode(PNG).decode()},
        headers=headers("cara-test"),
    )
    assert made.status_code == 200, made.text
    r = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={"text": "chart", "attachments": [f"{made.json()['file_id']}@{made.json()['version']}"]},
        headers=headers("cara-test"),
    )
    assert r.status_code == 200, r.text
    src = r.json()["comment"]["refs"]["attachments"][0]["src"]
    assert api.get(src, headers={"Range": "bytes=0-1"}).status_code == 206
    with api.app.state.store.transaction() as c:  # the task is handed to Ben: Cara no longer reads it
        c.execute("UPDATE tasks SET requester_id='human:ben' WHERE id=?", (tid,))
    assert api.get(f"/api/v2/tasks/{tid}/comments", headers=headers("cara-test")).status_code in (403, 404)
    for request in ({"Range": "bytes=0-1"}, {"Range": "bytes=4-9"}, {}):
        assert api.get(src, headers=request).status_code == 404


def test_a_chat_visual_is_refused_to_everyone_outside_the_chat(api):
    _, attempt = turn(api)
    fid, _ = png(api, attempt)
    message = bot_reply(api, attempt, attachments=[f"{fid}@1"]).json()
    for other in ("cara-test",):
        assert api.get("/api/v2/messages/" + message["id"], headers=headers(other)).status_code in (403, 404)
        assert api.get(f"/api/v2/files/{fid}", headers=headers(other)).status_code == 404
        assert api.get("/visuals/" + V.mint(api.app.state.visual_key, "human:cara", fid, 1)).status_code == 404


def snapshot_item(api, cid, mid, who):
    got = api.get(f"/api/v2/conversations/{cid}/snapshot", headers=headers(who))
    if got.status_code != 200:
        return got.status_code
    [item] = next(m for m in got.json()["messages"] if m["id"] == mid)["refs"]["attachments"]
    return item


def test_the_snapshot_and_the_live_stream_give_each_reader_the_visual_and_nobody_else(api, live):
    """The conversation snapshot (what the app opens a chat or task with) and the live stream (a new comment arriving)
    carry the same fresh address as the message routes, for a private task's comment and a chat reply alike."""
    _, attempt = turn(api)
    png_id, _ = png(api, attempt)
    reply = bot_reply(api, attempt, attachments=[{"ref": f"{png_id}@1", "title": "Signups"}])
    assert reply.status_code == 200, reply.text
    reply = reply.json()
    tid, fid, comment = visual_on_task(api, private=True)
    with api.app.state.store.read() as c:
        room = c.execute("SELECT conversation_id FROM tasks WHERE id=?", (tid,)).fetchone()[0]
    for cid, mid, file_id in ((room, comment["id"], fid), (reply["conversation_id"], reply["id"], png_id)):
        item = snapshot_item(api, cid, mid, "ben-test")
        assert (item["file_id"], item["current_version"], item["removed"]) == (file_id, 1, False)
        assert api.get(item["src"]).status_code == 200
        assert snapshot_item(api, cid, mid, "cara-test") in (403, 404)  # not a reader: no snapshot at all

    stream = live("ben-test", f"?topics=messages&conversation={room}")
    assert stream.status == 200
    stream.until(lambda e: e["event"] in ("keepalive", "cursor", "messages"))
    made = api.post(
        f"/api/v2/tasks/{tid}/files", json={"name": "next.html", "text": "<p>next</p>"}, headers=headers("ben-test")
    ).json()
    sent = api.post(
        f"/api/v2/tasks/{tid}/comments",
        json={"text": "next", "attachments": [{"ref": f"{made['file_id']}@{made['version']}", "title": "Next"}]},
        headers=headers("ben-test"),
    ).json()
    event = stream.until(
        lambda e: e["event"] == "messages" and (e["data"].get("message") or {}).get("id") == sent["comment"]["id"]
    )
    [item] = event["data"]["message"]["refs"]["attachments"]
    assert item["title"] == "Next" and item["removed"] is False and api.get(item["src"]).status_code == 200


def test_dropping_an_embed_or_frame_keeps_the_rest_of_the_page():
    """embed and frame have no end tag: dropping one must not drop what follows, alone or inside a dropped object."""
    for page in (
        '<p>before</p><embed src="old.pdf"><p>after</p>',
        '<p>before</p><object data="x.swf"><embed src="y.swf"><p>fallback</p></object><p>after</p>',
        '<p>before</p><frame src="f.html"><p>after</p>',
    ):
        cleaned, unembedded = V.clean(page.encode(), "page", base=False)
        assert b"<p>before</p>" in cleaned and b"<p>after</p>" in cleaned, cleaned
        assert b"embed" not in cleaned and b"frame" not in cleaned and b"object" not in cleaned
        assert b"fallback" not in cleaned  # a dropped container's own content still goes


def test_unquoted_src_and_both_srcset_forms_are_embedded_and_survive_the_server(tmp_path):
    """Spec 2 for ordinary HTML: every local image a browser would load ends up a data: URI the server keeps."""
    from clients import visual_embed

    (tmp_path / "a.png").write_bytes(PNG)
    other = b"\x89PNG\r\n\x1a\n" + b"\x01" * 64
    (tmp_path / "b.png").write_bytes(other)
    (tmp_path / "page.html").write_text(
        '<img src=a.png><img src=\'b.png\'><img srcset="a.png 1x,b.png 2x"><img srcset="b.png 1x, a.png 2x">'
    )
    data, embedded, unembedded = visual_embed.embed(tmp_path, "page.html")
    assert unembedded == [] and b"a.png" not in data and b"b.png" not in data
    cleaned, removed = V.clean(data, "page", base=False)
    assert removed == []
    for image in (PNG, other):
        assert cleaned.count(base64.b64encode(image).decode().encode()) == 3


def test_an_older_task_attachment_stays_a_plain_file(api):
    """A task attachment from before versioned files (task_assets) is still attached, as the plain file it was:
    a picture, a clean page and a page cleaning would change all post, none becomes a visual or is marked removed."""
    from backend.auth import Identity
    from backend.blobs import register

    tid = post(api, "tasks", {"owner": "ops", "title": "Old files", "body": "x", "private": False}, "ben-test")["id"]
    refs = []
    for name, data, mime in (
        ("old.png", PNG, "image/png"),
        ("clean.html", b"<p>report</p>", "text/html"),
        ("remote.html", b'<img src="remote.png"><p>report</p>', "text/html"),
    ):
        digest = api.app.state.blobs.put(data, mime)
        with api.app.state.store.transaction() as c:
            old = register(c, Identity("human:ben", "admin"), digest, len(data), name, mime)
            c.execute("INSERT INTO task_assets VALUES(?,?)", (tid, old["id"]))
        refs.append(f"{old['id']}@1")
    r = api.post(
        f"/api/v2/tasks/{tid}/comments", json={"text": "old ones", "attachments": refs}, headers=headers("ben-test")
    )
    assert r.status_code == 200, r.text
    listed = api.get(f"/api/v2/tasks/{tid}/comments", headers=headers("ben-test")).json()["comments"]
    for read in (r.json()["comment"], next(m for m in listed if m["id"] == r.json()["comment"]["id"])):
        items = read["refs"]["attachments"]
        assert [a["ref"] for a in items] == refs and {a["kind"] for a in items} == {"file"}
        assert not any("src" in a or a.get("removed") for a in items)
    for ref in refs:  # the bytes are as they were: nothing was rewritten
        assert api.get("/api/v2/files/" + ref.split("@")[0], headers=headers("ben-test")).status_code == 200


# ---------------------------------------------------------------------------------------------- serving (22)
def test_the_visual_route_is_apart_from_the_sign_in_and_runs_the_page_as_written(api):
    """Spec 22, as changed for live pages: the page runs as written (scripts, forms, storage, loads) under a sandbox
    that keeps same-origin for the visual address alone, framed only by the app; it never sets a cookie, and the app's
    own sign-in does not open it."""
    tid, fid, comment = visual_on_task(api, private=False)
    src = comment["refs"]["attachments"][0]["src"]
    r = api.get(src)
    rule = r.headers["content-security-policy"]
    ancestors = " ".join(V.ancestors(api.app.state.store.settings))
    assert rule == (
        "sandbox allow-scripts allow-same-origin allow-forms allow-popups allow-popups-to-escape-sandbox "
        f"allow-downloads allow-modals; frame-ancestors {ancestors}"
    )
    assert "allow-top-navigation" not in rule and "default-src" not in rule
    assert "set-cookie" not in r.headers and r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["cross-origin-resource-policy"] == "cross-origin"
    assert "no-transform" in r.headers["cache-control"].split(", ")  # Cloudflare leaves the page's bytes alone
    stored = api.get(f"/api/v2/files/{fid}", headers=headers("ben-test")).content
    script = (pathlib.Path(V.__file__).with_name("visual-reporter.js")).read_text().strip()
    assert V.REPORTER == script and r.content == stored + f"<script>{script}</script>".encode()
    svg = V.policy("svg", ["'self'"])
    assert svg.startswith("default-src 'none'") and svg.endswith("; sandbox"), "an SVG stays closed"
    # The signed-in app has no way in without the token, and the token needs no cookie.
    assert api.get("/visuals/", headers=headers("ben-test")).status_code == 404
    assert api.get("/visuals/nonsense", headers=headers("ben-test")).status_code == 404


def test_the_visual_address_answers_visuals_and_health_alone(api):
    """An author's page runs there with same-origin: the app's sign-in, API and web app never answer on its host, so
    the page cannot reach them as its own origin. The app's own host is unchanged."""
    _, _, comment = visual_on_task(api, private=False)
    src = comment["refs"]["attachments"][0]["src"]
    assert src.startswith(VISUALS + "/visuals/") and api.get(src).status_code == 200
    assert api.head(src).status_code == 200
    assert api.get(VISUALS + "/healthz").status_code == 200
    me = headers("ben-test")
    for path in ("/api/v2/config", "/", "/auth/login", "/auth/callback?code=x&state=y"):
        assert api.get(VISUALS + path, headers=me).status_code == 404, path
    assert api.post(VISUALS + "/api/v2/tasks", json={"title": "x"}, headers=me).status_code == 404
    assert api.post(VISUALS + src[len(VISUALS) :]).status_code == 404  # a visual is read, never written
    host = V.hostname(VISUALS)
    for other in (f"{host}:8080", f"{host}.", f"{host.upper()}.:443"):  # any port, a trailing dot: still its host
        assert api.get("/api/v2/config", headers={**me, "host": other}).status_code == 404, other
    assert api.get("/api/v2/config", headers=me).status_code == 200
    assert api.get("/healthz").status_code == 200


def test_video_on_the_visual_route_serves_byte_ranges(api):
    """3/4 test 13 needs seeking: bytes=0-1, a mid-file range, and a range past the end."""
    _, attempt = turn(api)
    data = bytes(range(256)) * 8
    made = publish(api, attempt, name="clip.mp4", text=None, content_base64=base64.b64encode(data).decode())
    assert made.status_code == 200, made.text
    fid = made.json()["file"]["id"]
    message = bot_reply(api, attempt, attachments=[{"ref": f"{fid}@1", "title": "Clip"}]).json()
    read = api.get("/api/v2/messages/" + message["id"], headers=headers("ben-test")).json()
    [item] = read["refs"]["attachments"]
    assert item["kind"] == "video"
    first = api.get(item["src"], headers={"Range": "bytes=0-1"})
    assert first.status_code == 206 and first.headers["content-range"] == f"bytes 0-1/{len(data)}"
    assert first.content == data[:2]
    middle = api.get(item["src"], headers={"Range": "bytes=1000-1099"})
    assert middle.status_code == 206 and middle.content == data[1000:1100]
    assert api.get(item["src"], headers={"Range": f"bytes={len(data) + 5}-"}).status_code == 416
    assert "sandbox" in middle.headers["content-security-policy"] and "set-cookie" not in middle.headers


def test_tokens_are_signed_expire_and_stay_stable_within_half_their_life():
    key = b"k" * 32
    token = V.mint(key, "human:ben", "f", 3, now=0)
    assert V.read(key, token, now=0) == ("human:ben", "f", 3, "")
    assert V.read(key, token, now=V.LIFE) is None
    assert V.read(b"x" * 32, token, now=0) is None
    assert V.mint(key, "human:ben", "f", 3, now=V.LIFE // 2 - 1) == token
    assert V.mint(key, "human:ben", "f", 3, now=V.LIFE // 2) != token


def test_actual_config_projects_visual_origin_only_after_api_auth_without_private_settings(api, monkeypatch):
    settings = api.app.state.store.settings
    for path in ("/api/me", "/api/v2/config"):
        assert api.get(path).status_code == 401
    monkeypatch.setattr(settings, "visual_origin", "")
    config = api.get("/api/v2/config", headers=headers()).json()
    assert (config["visual_origin"], config["visuals"]) == ("", "media")
    monkeypatch.setattr(
        settings, "visual_origin", replace(settings, visual_origin="https://visuals.acme-files.example/").visual_origin
    )
    monkeypatch.setattr(settings, "oidc_client_secret", "synthetic-private-oidc-secret")
    monkeypatch.setattr(settings, "gateway_key", "synthetic-private-gateway-key")
    monkeypatch.setattr(settings, "screen_relay_key", "synthetic-private-screen-key")
    for path in ("/api/me", "/api/v2/config"):
        response = api.get(path, headers=headers("ben-test"))
        assert response.status_code == 200
        config = response.json()["config"] if path == "/api/me" else response.json()
        assert (config["visual_origin"], config["visuals"]) == ("https://visuals.acme-files.example", "full")
        assert "synthetic-private-" not in response.text
        assert not {"oidc_client_secret", "gateway_key", "screen_relay_key", "visual_key"} & config.keys()


def test_visual_projection_hides_legacy_credentials_and_bad_hosts_without_changing_runtime(api, monkeypatch):
    settings = api.app.state.store.settings
    for configured in (
        "https://synthetic-user:synthetic-visual-password@visuals.acme-files.example/",
        "https://@visuals.acme-files.example/",
        "https://bad_host.acme.example/",
        "https://visuals.acme-files.example:",
    ):
        legacy = replace(settings, visual_origin=configured).visual_origin
        monkeypatch.setattr(settings, "visual_origin", legacy)
        response = api.get("/api/v2/config", headers=headers())
        assert response.status_code == 200 and response.json()["visual_origin"] == ""
        assert "synthetic-visual-password" not in response.text
        assert settings.visual_origin == legacy and V.mode(settings) == "full"
    local = replace(settings, visual_origin="http://localhost:9001/").visual_origin
    monkeypatch.setattr(settings, "visual_origin", local)
    assert api.get("/api/v2/config", headers=headers()).json()["visual_origin"] == "http://localhost:9001"
    assert settings.visual_origin == local and V.mode(settings) == "full"


def test_a_persons_chat_upload_is_a_titled_versioned_visual_too(api):
    """Choice 2: a picture a person sends is a visual like a bot's; older clients keep the blob id and url."""
    r = api.post(
        "/api/v2/uploads/chat/ops",
        data={"text": "My sketch", "titles": '["Sketch"]'},
        files={"files": ("sketch.png", PNG, "image/png")},
        headers=headers("ben-test", "k-visual-1"),
    )
    assert r.status_code == 200, r.text
    message = r.json()["message"]
    [now] = message["refs"]["attachments"]  # the upload's own response
    assert now["src"].startswith(VISUALS + "/visuals/") and (now["current_version"], now["removed"]) == (1, False)
    read = api.get("/api/v2/messages/" + message["id"], headers=headers("ben-test")).json()
    [item] = read["refs"]["attachments"]
    assert item["url"] == "/api/v2/files/" + item["id"]  # unchanged for today's chips
    assert (item["title"], item["kind"], item["version"]) == ("Sketch", "image", 1)
    assert item["file_id"] != item["id"] and api.get(item["src"]).status_code == 200
    with api.app.state.store.read() as c:
        scope = c.execute("SELECT scope FROM bot_files WHERE id=?", (item["file_id"],)).fetchone()["scope"]
    assert scope == "conversation:" + message["conversation_id"]
    for other in ("cara", "ana"):  # the company owner included: a personal chat is not theirs
        assert api.get("/api/v2/files/" + item["file_id"], headers=headers(other + "-test")).status_code == 404
        token = V.mint(api.app.state.visual_key, "human:" + other, item["file_id"], 1)
        assert api.get("/visuals/" + token).status_code == 404


def test_a_file_from_one_chat_cannot_be_posted_into_another_by_someone_who_can_read_both(api):
    """The conversation check stands alone: Ben can open his ops chat's file, and still can't post it to cpo."""
    r = api.post(
        "/api/v2/uploads/chat/ops",
        data={"text": "Sketch"},
        files={"files": ("sketch.png", PNG, "image/png")},
        headers=headers("ben-test", "k-visual-2"),
    )
    fid = r.json()["message"]["refs"]["attachments"][0]["file_id"]
    assert api.get("/api/v2/files/" + fid, headers=headers("ben-test")).status_code == 200
    moved = api.post(
        "/api/v2/chat/cpo",
        json={"text": "Look", "attachments": [f"{fid}@1"]},
        headers=headers("ben-test", "k-visual-3"),
    )
    assert moved.status_code == 404, moved.text


def test_a_wav_on_a_task_is_an_audio_player_whatever_python_calls_its_type(api, monkeypatch):
    """QA d1c1857a: Python 3.15 guesses .wav as audio/vnd.wave, which was a file chip. JSON and multipart uploads
    store it as audio/wav, the comment shows an audio card, and the visual route serves it by range."""
    import mimetypes

    guess = mimetypes.guess_type  # the machine's own MIME tables vary; pin the guess QA saw on the shipped build
    monkeypatch.setattr(
        mimetypes,
        "guess_type",
        lambda name, *a, **k: ("audio/vnd.wave", None) if str(name).lower().endswith(".wav") else guess(name, *a, **k),
    )
    data = wav()
    task = post(api, "tasks", {"owner": "ops", "title": "Voice note", "body": "x", "private": True}, "ben-test")
    tid = task["id"]
    by_json = api.post(
        f"/api/v2/tasks/{tid}/files",
        json={"name": "private.wav", "content_base64": base64.b64encode(data).decode()},
        headers=headers("ben-test"),
    )
    by_form = api.post(
        f"/api/v2/tasks/{tid}/files",
        data={"name": "second.wav"},
        files={"file": ("second.wav", data, "application/octet-stream")},
        headers=headers("ben-test"),
    )
    for made in (by_json, by_form):
        assert made.status_code == 200, made.text
        r = api.post(
            f"/api/v2/tasks/{tid}/comments",
            json={"text": "Listen", "attachments": [f"{made.json()['file_id']}@{made.json()['version']}"]},
            headers=headers("ben-test"),
        )
        assert r.status_code == 200, r.text
        [item] = r.json()["comment"]["refs"]["attachments"]
        assert (item["kind"], item["content_type"]) == ("audio", "audio/wav"), item
        part = api.get(item["src"], headers={"Range": "bytes=0-3"})
        assert part.status_code == 206 and part.content == b"RIFF" and part.headers["content-type"] == "audio/wav"


def test_a_wav_already_stored_or_sent_as_audio_vnd_wave_still_plays_inline(api):
    """Versions stored before the fix, and a browser that sends audio/vnd.wave, keep the audio card."""
    assert V.kind_of("audio/vnd.wave", 1000) == "audio" and V.stored_type("audio/vnd.wave") == "audio/wav"
    r = api.post(
        "/api/v2/uploads/chat/ops",
        data={"text": "My voice note"},
        files={"files": ("note.wav", wav(), "audio/vnd.wave")},
        headers=headers("ben-test", "k-visual-wav"),
    )
    assert r.status_code == 200, r.text
    [item] = r.json()["message"]["refs"]["attachments"]
    assert item["kind"] == "audio" and item["src"].startswith(VISUALS + "/visuals/")


def test_a_bot_is_never_handed_a_visual_address_the_visual_route_refuses(api):
    """Dev 319: the visual route rebuilds a bot reader without its run, so it cannot see a chat's files. A bot reading
    its chat reply gets the file chip (no address) rather than a link that always 404s; the person keeps theirs, and
    a bot's address for a task file still opens."""
    _, attempt = turn(api)
    fid, _ = png(api, attempt)
    made = publish(
        api, attempt, name="clip.mp4", text=None, content_base64=base64.b64encode(bytes(range(256))).decode()
    )
    assert made.status_code == 200, made.text
    clip = made.json()["file"]["id"]
    media_settled(api)
    with api.app.state.store.transaction() as c:  # a video with its poster ready, as file_metadata leaves it
        c.execute(
            "UPDATE bot_file_versions SET poster_blob_id=(SELECT blob_id FROM bot_file_versions WHERE file_id=?) "
            "WHERE file_id=?",
            (fid, clip),
        )
    sent = bot_reply(api, attempt, attachments=[f"{fid}@1", f"{clip}@1"])
    assert sent.status_code == 200, sent.text
    message = sent.json()
    for read in (message, api.get("/api/v2/messages/" + message["id"], headers=headers(attempt["token"])).json()):
        picture, video = read["refs"]["attachments"]
        assert (picture["file_id"], video["file_id"], video["kind"]) == (fid, clip, "video")
        for item in (picture, video):
            assert not item["removed"] and item["current_version"] == 1
            assert item.get("src") is None and item.get("poster_url") is None, item
    picture, video = api.get("/api/v2/messages/" + message["id"], headers=headers("ben-test")).json()["refs"][
        "attachments"
    ]
    for address in (picture["src"], video["src"], video["poster_url"]):  # the person's addresses are unchanged
        assert api.get(address).status_code in (200, 206), address

    tid, task_fid, comment = visual_on_task(api, private=False)
    listed = api.get(f"/api/v2/tasks/{tid}/comments", headers=headers(attempt["token"]))
    assert listed.status_code == 200, listed.text
    [item] = next(m for m in listed.json()["comments"] if m["id"] == comment["id"])["refs"]["attachments"]
    assert item["file_id"] == task_fid and api.get(item["src"]).status_code == 200


def test_a_reader_acting_for_someone_else_gets_a_working_address(api):
    """A bot acting for its requester, or a person through Agent Ops, reads as two actors (task_privacy.actor). Their
    visual address names one reader: the tuple once crashed the task page with a 500 and could not be signed."""
    from backend.auth import Identity
    from backend.store import H

    tid, fid, comment = visual_on_task(api, private=False)
    settings = api.app.state.store.settings
    for who in (
        Identity("bot:ops", "bot", task_actor="human:ben"),
        Identity("human:ben", "human", task_actor="bot:ops"),
    ):
        with api.app.state.store.read() as c:
            [message] = V.for_reader(api.app, settings, c, who, [H.message(c, comment["id"])])
        [item] = message["refs"]["attachments"]
        assert not item["removed"] and item["src"], who
        assert api.get(item["src"]).status_code == 200, who


def test_first_requests_at_once_share_one_whole_secret(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    monkeypatch.delenv("TICO_VISUAL_SECRET", raising=False)
    settings, start = SimpleNamespace(db_path=tmp_path / "hub.db"), threading.Barrier(16)

    def first():
        start.wait()
        return V.secret(settings)

    with ThreadPoolExecutor(16) as pool:
        keys = set(pool.map(lambda _: first(), range(16)))
    assert len(keys) == 1 and len(keys.pop()) == 64
    assert [p.name for p in tmp_path.iterdir()] == [V.SECRET_FILE]


# FV-16 visuals: GET /visuals/<token> makes the read checks the file's own download makes (files.version_refusal), on
# the owner and access list as stored now, refuses an archived page, and checks the reader again in the read that
# fills a live page. A cached Needs you is dropped the moment a teammate's access narrows (needs_share.MARK_SQL).
ON_VISUALS = {"host": "visuals.localhost:9001"}
LIVE = b'<html><body><h1>Asks</h1><tico-tasks waiting-on="viewer" limit="5"></tico-tasks></body></html>'


@pytest.fixture
def no_hosted_copy(api, monkeypatch):
    """Pages are served here in full on the visual address, with no hosted copy to send the reader to."""
    from backend import tico_storage

    monkeypatch.setattr(tico_storage, "visual_link", lambda *args, **kwargs: None)


def live_page(api, attempt, task, name="asks.html", data=LIVE):
    made = api.post(
        "/api/v2/pages",
        params={"name": name, "task": task},
        content=data,
        headers={**headers(attempt["token"]), "Content-Type": "text/html"},
    )
    assert made.status_code == 200, made.text
    return made.json()["page"]["file_id"]


def view(api, fid, who, version=1):
    token = V.mint(V.key_for(api.app, api.app.state.store.settings), "human:" + who, fid, version)
    return api.get("/visuals/" + token, headers=ON_VISUALS, follow_redirects=False)


def shared_page(api, data=LIVE):
    _, attempt = turn(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Weekly review", "body": "x", "private": False}, "ben-test")
    return task["id"], live_page(api, attempt, task["id"], data=data)


def finance_chart(api):
    """A chart of the Finance bot that only Cara may read, filed with no request in between."""
    data = PNG
    with api.app.state.store.transaction() as c:
        digest = api.app.state.blobs.put(data, "image/png")
        item = register(c, Identity("bot:finance", "bot"), digest, len(data), "chart.png", "image/png")
        row, _, _ = api.app.state.files.add_version(
            c,
            bot="finance",
            actor="bot:finance",
            scope="bot",
            task=None,
            conversation=None,
            attempt="",
            identity="upload:chart",
            title="Chart",
            name="chart.png",
            mime="image/png",
            blob_id=item["id"],
            digest=digest,
            size=len(data),
        )
        restrict(c, "finance", people=["cara"])
    return row["id"]


def test_a_visual_is_refused_when_the_downloads_check_refuses_its_version(api, monkeypatch, no_hosted_copy):
    """A postal scan's grant (files.version_refusal's mail fence) refuses the bytes on the download; the visual route
    refuses them too."""
    _, fid = shared_page(api, b"<p>plain page</p>")
    assert view(api, fid, "cara").status_code == 200
    monkeypatch.setattr(postal_mail, "scan_access", lambda *a, **kw: False)
    assert api.get(f"/api/v2/files/{fid}/versions/1", headers=headers("cara-test")).status_code == 404
    assert view(api, fid, "cara").status_code == 404


def test_an_archived_page_is_refused_on_the_visual_route(api, no_hosted_copy):
    _, fid = shared_page(api, b"<p>plain page</p>")
    assert view(api, fid, "cara").status_code == 200
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE pages SET archived=1 WHERE file_id=?", (fid,))
    assert view(api, fid, "cara").status_code == 404


def test_a_visual_is_refused_once_the_stored_access_list_takes_the_readers_admin_away(api, no_hosted_copy):
    """The route has no sign-in, so nothing else adopts the stored owner and access list for it (auth.sync_access):
    once Ben is made a plain member in the database, with no request in between, he no longer reads as an Admin a file
    of the Finance bot that only Cara may read."""
    from backend import access as Access

    fid = finance_chart(api)
    # A signed-in request adopts the access list as it stands (Ben an Admin), as one always has before a visual.
    assert api.get(f"/api/v2/files/{fid}/versions/1", headers=headers("ben-test")).status_code == 200
    assert view(api, fid, "ben").status_code == 200  # Ben reads it as an Admin
    with api.app.state.store.transaction() as c:
        stored = Access._load_json(c, Access.ACCESS) or {}
        admins = [e for e in Access.load_access(c, api.app.state.store.settings)["admins"] if e != "ben@acme.example"]
        Access._store(c, Access.ACCESS, {**stored, "admins": admins})
    assert view(api, fid, "ben").status_code == 404


def test_a_visual_is_refused_when_the_access_list_changes_between_adopting_it_and_the_read(
    api, monkeypatch, no_hosted_copy
):
    """Ben's admin is taken away after the route adopts the access list and before its snapshot begins: the snapshot
    reads the newer list, so the policy in force is not the one it reads, and nothing is served on the old one."""
    from backend import access as Access

    fid = finance_chart(api)
    assert view(api, fid, "ben").status_code == 200  # Ben reads it as an Admin
    auth, adopt = api.app.state.auth, api.app.state.auth.sync_access

    def adopt_then_demote(c):
        adopt(c)
        monkeypatch.setattr(auth, "sync_access", adopt)  # once
        with api.app.state.store.transaction() as w:
            stored = Access._load_json(w, Access.ACCESS) or {}
            admins = [
                e for e in Access.load_access(w, api.app.state.store.settings)["admins"] if e != "ben@acme.example"
            ]
            Access._store(w, Access.ACCESS, {**stored, "admins": admins})

    monkeypatch.setattr(auth, "sync_access", adopt_then_demote)
    assert view(api, fid, "ben").status_code == 404
    assert view(api, fid, "ben").status_code == 404  # the next request adopts the list: still not an Admin


def test_access_taken_away_between_the_first_read_and_the_live_fill_is_honoured(api, monkeypatch, no_hosted_copy):
    """The page is restricted (Cara no longer reads it) after the route's first read and before it fills the live
    tags in a read of its own: the second read checks Cara again and refuses."""
    tid, fid = shared_page(api)
    assert view(api, fid, "cara").status_code == 200
    real = V.has_live

    def revoked_meanwhile(text):
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE tasks SET private=1, requester_id='human:ben' WHERE id=?", (tid,))
            c.execute("UPDATE pages SET audience=? WHERE file_id=?", (json.dumps({"people": ["ben"]}), fid))
        return real(text)

    monkeypatch.setattr(V, "has_live", revoked_meanwhile)
    filled = []
    monkeypatch.setattr(V, "fill_live", lambda text, c, who, *rest: filled.append(who) or text)
    assert view(api, fid, "cara").status_code == 404
    assert filled == []


@pytest.fixture
def fresh_needs():
    needs_share.clear()
    yield
    needs_share.clear()


def narrowed(api, change):
    """Builds of one viewer's list before and after `change` commits a teammate_accesses write."""
    built = []

    def build():
        built.append(1)
        return [{"n": len(built)}]

    def once():
        with api.app.state.store.read_transaction() as c:
            return needs_share.items(c, "viewer", "", build, build)

    once()
    once()
    assert len(built) == 1  # kept at the same mark
    with api.app.state.store.transaction() as c:
        change(c)
    once()
    return len(built)


def _row(c, access):
    c.execute(
        "INSERT INTO teammate_accesses (id,target_type,target_id,access,revision,updated_by,created_at,updated_at) "
        "VALUES ('ta1','human','cara',?,1,'human:ana','2026-11-01','2026-11-01')",
        (json.dumps(access),),
    )


def test_a_kept_needs_you_is_built_again_when_a_teammates_access_row_narrows(api, fresh_needs):
    with api.app.state.store.transaction() as c:
        _row(c, {"see": {"everyone": True}})

    def narrow(c):
        c.execute(
            "UPDATE teammate_accesses SET access=?,revision=revision+1 WHERE id='ta1'",
            (json.dumps({"see": {"people": ["ana"]}}),),
        )

    assert narrowed(api, narrow) == 2


def test_a_kept_needs_you_is_built_again_when_a_teammates_access_row_is_deleted(api, fresh_needs):
    with api.app.state.store.transaction() as c:
        _row(c, {"see": {"people": ["ana", "ben"]}})
        # A newer row stays, so the newest update time does not move: only the count and revisions see the delete.
        c.execute(
            "INSERT INTO teammate_accesses (id,target_type,target_id,access,revision,updated_by,created_at,updated_at) "
            "VALUES ('ta2','human','dan','{}',1,'human:ana','2026-11-20','2026-11-20')"
        )
    assert narrowed(api, lambda c: c.execute("DELETE FROM teammate_accesses WHERE id='ta1'")) == 2
